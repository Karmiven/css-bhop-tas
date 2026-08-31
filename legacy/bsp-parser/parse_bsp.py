"""Извлечение геометрии коллизий из .bsp для simulator/.

Берёт solid-браши WORLDSPAWN'а карты (не всех brush-моделей — см. ниже,
почему это важно), сохраняя их как ГРУППЫ плоскостей: один браш = одна
выпуклая группа (см. simulator/include/movement.h — браш нельзя
раскладывать в плоский список плоскостей, иначе трассировка ломается на
любой карте с более чем парой брашей).

Почему только worldspawn: brush-сущности (func_buyzone, func_illusionary,
trigger_soundscape и т.п.) на реальной карте (de_dust2) оказались с
CONTENTS_SOLID в сырых данных браша, хотя игроки физически проходят
сквозь них — их solidity в игре определяется типом сущности, а не
геометрией. Проверено: func_buyzone у T-спавна de_dust2 перекрывает саму
точку спавна и ломает трассировку, если её включить. Worldspawn-браши
находятся обходом дерева листьев (`bmodels[worldspawn].node.iter_leafs()`,
`leaf.brushes`) — двери/кнопки/зоны сами не участвуют в этом дереве.

О displacement surfaces: базовый collision-браш компилятора карты
("collision hull") под displacement-поверхностью НЕ обязательно совпадает
с реальным видимым рельефом — на bhop_monster_jam разница дошла до ~67
юнитов по высоте (проверено вживую: бот проваливался в текстуру пола).
Поэтому displacement обрабатывается отдельно (см. `extract_displacements`)
и добавляется как собственные коллизионные браши: DISPINFO/DISP_VERTS
парсятся вручную (srctools 2.7.0 не даёт готового API), поверхность
триангулируется по стандартному алгоритму Valve (билинейная интерполяция
grid corner'ов + displacement-вектор на вершину), и каждый треугольник
превращается в выпуклую треугольную призму (5 плоскостей: сама
поверхность, дно на глубине `thickness`, и три боковые грани) — это
позволяет переиспользовать существующий convex-brush трассировщик
симулятора без единой строчки нового C++.

Displacement-геометрия извлекается только в форме, пригодной для
использования: она даёт на порядок больше треугольников, чем обычных
брашей на всей карте (bhop_monster_jam: 2370 plane-брашей против ~25000
displacement-треугольников при полном извлечении), а TraceMove в
simulator/ — линейный перебор брашей на тик, так что полное извлечение
сделает CMA-ES-оптимизацию непрактично медленной. По умолчанию
displacement не извлекается; --disp-near X,Y,Z --disp-radius R ограничивает
извлечение окрестностью конкретного сегмента (ровно то, чем оперирует
optimizer/ — один checkpoint за раз).

Использование:
    python parse_bsp.py path/to/map.bsp -o collision.json
    python parse_bsp.py path/to/map.bsp -o collision.json \
        --disp-near 640,-2432,3712 --disp-radius 300
"""

import argparse
import json
import struct
import sys

from srctools.bsp import BSP, BSP_LUMPS
from srctools.const import BSPContents

DISPINFO_STRUCT_SIZE = 176
DISP_VERT_STRUCT_SIZE = 20
# PlaneDistance в simulator/ расширяет каждую плоскость по хитбоксу игрока
# (Minkowski sum, ±16 по XY и до 72 по Z — см. simulator/src/movement.cpp).
# Для нижней грани призмы это добавляет фиксированные 72 юнита в сторону
# "внутрь" (kHullMaxs.z) — если сама призма тоньше этого расширения, нижняя
# грань "перекрывает" верхнюю и трассировка ломается (эмпирически: даже 2
# соседних треугольника зависают намертво). Толщина должна с запасом
# превышать 72, иначе экструзия геометрически бессмысленна для этого
# трассировщика.
DISP_EXTRUDE_THICKNESS = 200.0
DISP_SIDE_INSET = 0.25  # зазор между соседними призмами, см. _triangle_prism_brush
DISP_GRID_STRIDE_DIVISIONS = 4  # ~4 ячейки поперёк грани независимо от power, см. extract_displacements


def parse_world_brushes(bsp: BSP) -> list[dict]:
    worldspawn_ent = next(e for e in bsp.bmodels if e["classname"] == "worldspawn")
    world_model = bsp.bmodels[worldspawn_ent]
    world_brush_ids = {
        id(brush) for leaf in world_model.node.iter_leafs() for brush in leaf.brushes
    }

    brushes = []
    for brush in bsp.brushes:
        if id(brush) not in world_brush_ids:
            continue  # brush-сущность (дверь, buyzone, триггер и т.п.) — не статическая геометрия
        if not (brush.contents & BSPContents.SOLID):
            continue  # вода и т.п. — не геометрия для трассировки коллизий

        planes = [
            {
                "normal": [side.plane.normal.x, side.plane.normal.y, side.plane.normal.z],
                "distance": side.plane.dist,
            }
            for side in brush.sides
        ]
        brushes.append({"planes": planes})

    return brushes


def _vec_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _vec_add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _vec_scale(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _vec_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec_cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec_length(a):
    return _vec_dot(a, a) ** 0.5


def _vec_normalize(a):
    length = _vec_length(a)
    if length < 1e-9:
        return (0.0, 0.0, 1.0)
    return _vec_scale(a, 1.0 / length)


def _lerp(a, b, t):
    return _vec_add(a, _vec_scale(_vec_sub(b, a), t))


def _triangle_prism_brush(v0, v1, v2, up_normal) -> dict | None:
    """Треугольная призма (5 плоскостей) вокруг треугольника v0,v1,v2,
    вытянутая на DISP_EXTRUDE_THICKNESS вдоль -up_normal.
    """
    edge_a = _vec_sub(v1, v0)
    edge_b = _vec_sub(v2, v0)
    normal = _vec_cross(edge_a, edge_b)
    if _vec_length(normal) < 1e-6:
        return None  # вырожденный треугольник (нулевая площадь)
    normal = _vec_normalize(normal)
    if _vec_dot(normal, up_normal) < 0:
        normal = _vec_scale(normal, -1.0)

    top_distance = _vec_dot(normal, v0)
    planes = [{"normal": list(normal), "distance": top_distance}]

    # Дно и боковые грани тянутся строго вертикально (вдоль -Z), а не вдоль
    # нормали треугольника: два соседних треугольника displacement почти
    # всегда имеют слегка разные нормали (поверхность гладкая), и экструзия
    # вдоль своей нормали у каждого даёт несовпадающие боковые грани — призмы
    # соседних треугольников перекрываются на изгибах и торчат выше реальной
    # поверхности (эмпирически: бот оседал на 3832 вместо настоящих 3779).
    # Вертикальная экструзия у смежных треугольников с общим ребром всегда
    # даёт одну и ту же боковую плоскость — нахлёста нет.
    min_z = min(v0[2], v1[2], v2[2])
    bottom_z = min_z - DISP_EXTRUDE_THICKNESS
    planes.append({"normal": [0.0, 0.0, -1.0], "distance": -bottom_z})

    verts = (v0, v1, v2)
    for i in range(3):
        a = verts[i]
        b = verts[(i + 1) % 3]
        c = verts[(i + 2) % 3]
        edge_horiz = (b[0] - a[0], b[1] - a[1], 0.0)
        side_normal = _vec_cross(edge_horiz, (0.0, 0.0, 1.0))
        if _vec_length(side_normal) < 1e-6:
            continue  # ребро строго вертикально в проекции XY — вырождено, пропускаем
        side_normal = _vec_normalize(side_normal)
        distance = _vec_dot(side_normal, a)
        if _vec_dot(side_normal, c) > distance:
            side_normal = _vec_scale(side_normal, -1.0)
            distance = _vec_dot(side_normal, a)
        # Соседние треугольники по общему ребру дают геометрически совпадающую
        # боковую плоскость — призмы касаются друг друга ВПЛОТНУЮ по всей
        # высоте, и трассировщик (рассчитанный на редкие изолированные браши)
        # застревает, одновременно "касаясь" сразу нескольких брашей у любой
        # внутренней вершины сетки (проверено: с одной изолированной призмой
        # движение работает, со всеми 512 — зависает намертво). Небольшой
        # зазор между соседями решает эту вырожденность ценой микроскопической
        # (доли юнита) щели, не влияющей на игровое движение.
        planes.append({"normal": list(side_normal), "distance": distance - DISP_SIDE_INSET})

    return {"planes": planes}


def extract_displacements(
    bsp: BSP, near: tuple[float, float, float] | None, radius: float
) -> list[dict]:
    dispinfo_raw = bsp.get_lump(BSP_LUMPS.DISPINFO)
    dispvert_raw = bsp.get_lump(BSP_LUMPS.DISP_VERTS)

    disp_verts = [
        struct.unpack_from("<5f", dispvert_raw, i)
        for i in range(0, len(dispvert_raw), DISP_VERT_STRUCT_SIZE)
    ]

    brushes: list[dict] = []
    for i in range(0, len(dispinfo_raw), DISPINFO_STRUCT_SIZE):
        chunk = dispinfo_raw[i : i + DISPINFO_STRUCT_SIZE]
        start_pos = struct.unpack_from("<3f", chunk, 0)
        vert_start, _tri_start, power = struct.unpack_from("<iii", chunk, 12)
        map_face = struct.unpack_from("<H", chunk, 36)[0]

        face = bsp.faces[map_face]
        corners = [(e.a.x, e.a.y, e.a.z) for e in face.edges]
        if len(corners) != 4:
            continue  # displacement всегда на quad-грани — иначе данные повреждены

        start_idx = min(
            range(4), key=lambda idx: _vec_length(_vec_sub(corners[idx], start_pos))
        )
        corners = corners[start_idx:] + corners[:start_idx]
        c0, c1, c2, c3 = corners

        # face.plane.normal у displacement-граней этой карты уже указывает
        # "наружу" (вверх для пола) как есть; same_dir_as_plane относится к
        # ориентации выборки грани, а не к стороне плоскости, и подстановка
        # по нему давала перевёрнутые призмы (падение проходило сквозь пол).
        face_normal = face.plane.normal
        face_normal = (face_normal.x, face_normal.y, face_normal.z)

        side = 2**power + 1
        grid = [[None] * side for _ in range(side)]
        # Билинейная интерполяция: row идёт c0->c3 (левый край), col идёт c0->c1 (верхний край).
        for row in range(side):
            t = row / (side - 1)
            left = _lerp(c0, c3, t)
            right = _lerp(c1, c2, t)
            for col in range(side):
                s = col / (side - 1)
                base = _lerp(left, right, s)
                vert_idx = vert_start + row * side + col
                vec = disp_verts[vert_idx][0:3]
                dist = disp_verts[vert_idx][3]
                grid[row][col] = _vec_add(base, _vec_scale(vec, dist))

        # TraceBrush в simulator/ расширяет каждую грань браша по хитбоксу
        # игрока (32x32x72, Minkowski sum в PlaneDistance) — это осмысленно
        # только когда браш заметно крупнее хитбокса. Нативная сетка
        # displacement (здесь 32 юнита на ячейку при power=4) СРАВНИМА по
        # размеру с хитбоксом: расстояния до всех граней получаются глубоко
        # отрицательными уже в состоянии покоя, и трассировка стопорится на
        # fraction=0 — игрок замирает намертво (проверено: зависает даже с
        # двумя соседними треугольниками). Укрупняем сетку триангуляции в
        # DISP_GRID_STRIDE раз (высоты берём из уже посчитанного точного
        # grid, не переинтерполируем) — теряем мелкий рельеф, но ячейка
        # становится заметно больше хитбокса, и трассировщик снова корректен.
        stride = max(1, (side - 1) // DISP_GRID_STRIDE_DIVISIONS)
        for row in range(0, side - 1, stride):
            row_end = min(row + stride, side - 1)
            for col in range(0, side - 1, stride):
                col_end = min(col + stride, side - 1)
                p00 = grid[row][col]
                p01 = grid[row][col_end]
                p10 = grid[row_end][col]
                p11 = grid[row_end][col_end]

                for tri in ((p00, p01, p10), (p01, p11, p10)):
                    centroid = _vec_scale(
                        _vec_add(_vec_add(tri[0], tri[1]), tri[2]), 1.0 / 3.0
                    )
                    if near is not None:
                        if _vec_length(_vec_sub(centroid, near)) > radius:
                            continue
                    brush = _triangle_prism_brush(tri[0], tri[1], tri[2], face_normal)
                    if brush is not None:
                        brushes.append(brush)

    return brushes


def parse_bsp(bsp_path: str, disp_near: tuple[float, float, float] | None, disp_radius: float) -> dict:
    bsp = BSP(bsp_path)
    brushes = parse_world_brushes(bsp)
    disp_brush_count = 0
    if disp_near is not None:
        disp_brushes = extract_displacements(bsp, disp_near, disp_radius)
        disp_brush_count = len(disp_brushes)
        brushes.extend(disp_brushes)

    return {"map": bsp_path, "brushes": brushes, "displacement_brushes": disp_brush_count}


def _parse_xyz(text: str) -> tuple[float, float, float]:
    parts = [float(p) for p in text.split(",")]
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("ожидается 'x,y,z'")
    return (parts[0], parts[1], parts[2])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bsp_path", help="Путь к .bsp файлу карты")
    parser.add_argument(
        "-o", "--output", default="collision.json", help="Куда писать результат"
    )
    parser.add_argument(
        "--disp-near",
        type=_parse_xyz,
        default=None,
        help="Извлечь displacement-геометрию рядом с точкой 'x,y,z' "
        "(без этого флага displacement-поверхности не извлекаются вовсе — "
        "см. docstring этого файла про производительность)",
    )
    parser.add_argument(
        "--disp-radius",
        type=float,
        default=400.0,
        help="Радиус извлечения displacement вокруг --disp-near (юниты)",
    )
    args = parser.parse_args()

    try:
        result = parse_bsp(args.bsp_path, args.disp_near, args.disp_radius)
    except FileNotFoundError as exc:
        print(f"Файл не найден: {exc}", file=sys.stderr)
        return 1

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)

    print(
        f"Записано {len(result['brushes'])} брашей "
        f"(из них displacement: {result['displacement_brushes']}) в {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
