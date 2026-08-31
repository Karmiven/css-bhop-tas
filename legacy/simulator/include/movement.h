#pragma once

#include <vector>

// Минимальные структуры данных для симуляции движения игрока Source.
// Единицы измерения — как в движке (units, units/sec, градусы).

struct Vec3 {
    float x = 0.0f;
    float y = 0.0f;
    float z = 0.0f;
};

// Состояние игрока на конкретный тик.
struct PlayerState {
    Vec3 position;
    Vec3 velocity;
    float view_yaw = 0.0f;    // градусы
    float view_pitch = 0.0f;  // градусы
    bool on_ground = false;
};

// Инпут на один тик — то, что в реальной игре шлёт клиент серверу.
struct UserCmd {
    float forward_move = 0.0f;  // -1..1 (W/S)
    float side_move = 0.0f;     // -1..1 (A/D)
    float mouse_yaw_delta = 0.0f;
    float mouse_pitch_delta = 0.0f;
    bool jump = false;
    bool duck = false;
};

// Константы движения — зависят от конфига сервера (server.cfg), должны
// совпадать с реальным сервером для корректной калибровки.
struct MovementConstants {
    float sv_gravity = 800.0f;
    float sv_airaccelerate = 10.0f;
    float sv_accelerate = 10.0f;
    float sv_friction = 4.0f;
    // sv_maxspeed cvar на сервере — 320, но это лишь верхняя граница:
    // фактическую скорость игрока дополнительно режет скоростной кап
    // оружия (m_flMaxspeed), которого этот симулятор не моделирует.
    // 250 — эмпирически измеренное значение для дефолтного лоадаута
    // (пешее прохождение bhop_16384: 17700 юниц за 65.8с ≈ 269 u/s
    // средняя с учётом разгона и поворотов, что соответствует пределу
    // ~250 u/s, а не 320). Сверить заново при смене оружия/лоадаута бота.
    float sv_maxspeed = 250.0f;
    float sv_stopspeed = 100.0f;
    // sqrt(2 * sv_gravity * jump_height) даёт вертикальную скорость прыжка.
    // 57 — значение по умолчанию для Source engine (CS:S/CS:GO), в отличие
    // от 45 у GoldSrc/CS 1.6. Сверить с реальным сервером при калибровке.
    float jump_height = 57.0f;
    float tick_interval = 1.0f / 66.0f;  // подставить фактический тикрейт сервера
};

// Плоскость коллизии — формат совпадает с collision.json из bsp-parser/
// (normal + distance). Полупространство "снаружи" — там, где
// dot(point, normal) > distance; normal смотрит наружу, как в
// brush-плоскостях Source BSP.
struct CollisionPlane {
    Vec3 normal{0.0f, 0.0f, 1.0f};
    float distance = 0.0f;
};

// Один convex-браш — пересечение полупространств всех его плоскостей
// (твёрдое тело только там, где точка одновременно "внутри" каждой из
// них). Браш из одной плоскости — вырожденный случай: бесконечное
// полупространство, ровно то, что нужно для пола/стены без карты.
//
// Важно: НЕЛЬЗЯ просто держать один плоский список плоскостей со всей
// карты без группировки по брашам — тогда каждая плоскость трактуется
// как отдельное бесконечное препятствие, и игрок на любой реальной карте
// почти гарантированно окажется "с твёрдой стороны" какой-нибудь чужой
// далёкой плоскости, что ломает коллизию (проверено на de_dust2).
struct CollisionBrush {
    std::vector<CollisionPlane> planes;
};

struct CollisionWorld {
    std::vector<CollisionBrush> brushes;
};

// Плоский пол на заданной высоте — как единственная плоскость. Замена
// прежней CollisionWorld::ground_z для демо/тестов без реальной карты.
CollisionWorld MakeFlatGroundWorld(float ground_z = 0.0f);

// Основная функция симулятора: один тик движения.
PlayerState SimulateTick(const PlayerState& in,
                          const UserCmd& cmd,
                          const MovementConstants& consts,
                          const CollisionWorld& world);

// Прогон целой последовательности инпутов, для удобства optimizer/.
std::vector<PlayerState> SimulateRun(const PlayerState& initial,
                                      const std::vector<UserCmd>& cmds,
                                      const MovementConstants& consts,
                                      const CollisionWorld& world);
