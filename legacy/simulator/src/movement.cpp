#include "movement.h"

#include <cmath>
#include <cstdio>
#include <cstdlib>

namespace {

bool DebugTraceEnabled() {
    static bool enabled = std::getenv("SIM_DEBUG_TRACE") != nullptr;
    return enabled;
}

constexpr float kDegToRad = 3.14159265358979323846f / 180.0f;
// Air speed cap ("air control" 30 u/s) — то, что делает страф-джампинг
// возможным: AirAccelerate разгоняет только до 30 u/s за раз в направлении
// wishdir, но реальная скорость игрока может расти сверх этого при смене
// направления между тиками.
constexpr float kAirSpeedCap = 30.0f;

float Dot(const Vec3& a, const Vec3& b) {
    return a.x * b.x + a.y * b.y + a.z * b.z;
}

float Length(const Vec3& v) {
    return std::sqrt(Dot(v, v));
}

// Направление и скорость желаемого движения (аналог wishdir/wishspeed в
// gamemovement.cpp). forward_move/side_move — доли от sv_maxspeed, поэтому
// диагональное движение (W+D) даёт wish-вектор длиннее sv_maxspeed, как и
// в оригинальном движке — это не баг, Accelerate() всё равно ограничивает
// добавляемую скорость через wishspeed.
struct WishMove {
    Vec3 dir;
    float speed = 0.0f;
};

WishMove ComputeWish(const UserCmd& cmd, float yaw, const MovementConstants& consts) {
    float yaw_rad = yaw * kDegToRad;
    Vec3 forward{std::cos(yaw_rad), std::sin(yaw_rad), 0.0f};
    Vec3 right{std::sin(yaw_rad), -std::cos(yaw_rad), 0.0f};

    Vec3 wish_vel{
        (forward.x * cmd.forward_move + right.x * cmd.side_move) * consts.sv_maxspeed,
        (forward.y * cmd.forward_move + right.y * cmd.side_move) * consts.sv_maxspeed,
        0.0f,
    };

    WishMove wish;
    wish.speed = Length(wish_vel);
    if (wish.speed > 1e-6f) {
        wish.dir = {wish_vel.x / wish.speed, wish_vel.y / wish.speed, 0.0f};
    }
    return wish;
}

// Портировано из CGameMovement::Accelerate. Разгон на земле: добавляем
// скорость в направлении wishdir, ограничивая итог значением wishspeed
// (не давая просто накапливать скорость сверх желаемой).
void GroundAccelerate(PlayerState& state, const Vec3& wish_dir,
                       float wish_speed, const MovementConstants& consts) {
    float current_speed = Dot(state.velocity, wish_dir);
    float add_speed = wish_speed - current_speed;
    if (add_speed <= 0.0f) {
        return;
    }

    float accel_speed = consts.sv_accelerate * consts.tick_interval * wish_speed;
    if (accel_speed > add_speed) {
        accel_speed = add_speed;
    }

    state.velocity.x += accel_speed * wish_dir.x;
    state.velocity.y += accel_speed * wish_dir.y;
    state.velocity.z += accel_speed * wish_dir.z;
}

// Портировано из CGameMovement::AirAccelerate. Отличие от Accelerate —
// желаемая скорость обрезается до kAirSpeedCap при проверке "сколько ещё
// можно добавить", но сам accel_speed считается от НЕобрезанного wishspeed.
// Именно это несоответствие и позволяет страфом набирать скорость выше
// sv_maxspeed в воздухе.
void AirAccelerate(PlayerState& state, const Vec3& wish_dir,
                    float wish_speed, const MovementConstants& consts) {
    float capped_wish_speed = wish_speed > kAirSpeedCap ? kAirSpeedCap : wish_speed;

    float current_speed = Dot(state.velocity, wish_dir);
    float add_speed = capped_wish_speed - current_speed;
    if (add_speed <= 0.0f) {
        return;
    }

    float accel_speed = consts.sv_airaccelerate * consts.tick_interval * wish_speed;
    if (accel_speed > add_speed) {
        accel_speed = add_speed;
    }

    state.velocity.x += accel_speed * wish_dir.x;
    state.velocity.y += accel_speed * wish_dir.y;
    state.velocity.z += accel_speed * wish_dir.z;
}

// Портировано из CGameMovement::Friction. Действует только на земле —
// AirAccelerate уже не даёт скорости "теряться" в воздухе без причины.
void ApplyFriction(PlayerState& state, const MovementConstants& consts) {
    float speed = Length(state.velocity);
    if (speed < 0.1f) {
        return;
    }

    float control = speed < consts.sv_stopspeed ? consts.sv_stopspeed : speed;
    float drop = control * consts.sv_friction * consts.tick_interval;

    float new_speed = speed - drop;
    if (new_speed < 0.0f) {
        new_speed = 0.0f;
    }

    float scale = new_speed / speed;
    state.velocity.x *= scale;
    state.velocity.y *= scale;
    state.velocity.z *= scale;
}

// Стандартный standing hull CS:S относительно позиции (точка у ног):
// mins (-16,-16,0) .. maxs (16,16,72). Приседание (duck) даёт другой
// hull в реальном движке — здесь пока не моделируется (TODO).
constexpr Vec3 kHullMins{-16.0f, -16.0f, 0.0f};
constexpr Vec3 kHullMaxs{16.0f, 16.0f, 72.0f};

// Максимум "бампов" за тик — столько раз подряд можно соскользнуть с
// одной плоскости на другую в пределах одного тика (как PM_FlyMove в
// Quake/Source: угол между полом и стеной = минимум 2 бампа).
constexpr int kMaxBumps = 4;
// Порог наклона плоскости, на которой ещё можно стоять (~45°) — круче
// считается стеной, не полом.
constexpr float kMinGroundNormalZ = 0.7f;
constexpr float kGroundTraceDist = 2.0f;

// Компонент скорости вдоль normal убирается — скольжение вдоль
// поверхности при столкновении (PM_ClipVelocity в Quake/Source).
Vec3 ClipVelocity(const Vec3& in, const Vec3& normal) {
    float backoff = Dot(in, normal);
    return {
        in.x - normal.x * backoff,
        in.y - normal.y * backoff,
        in.z - normal.z * backoff,
    };
}

struct TraceResult {
    float fraction = 1.0f;  // доля пути до столкновения, 1.0 = без столкновений
    Vec3 normal{0.0f, 0.0f, 0.0f};
    bool hit = false;
};

// Небольшой зазор при пересечении грани — не даёт застревать в ней из-за
// погрешностей округления (как DIST_EPSILON в Quake/Source).
constexpr float kTraceEpsilon = 0.03125f;

// AABB игрока против плоскости сводится к точке против плоскости,
// сдвинутой на полу-протяжённость коробки вдоль normal (сумма
// Минковского) — тот же приём, которым Source/Quake разворачивают
// брашевые hull-ы под bbox игрока при компиляции карты.
float PlaneDistance(const Vec3& point, const CollisionPlane& plane) {
    float leading_extent =
        (plane.normal.x >= 0.0f ? kHullMins.x : kHullMaxs.x) * plane.normal.x +
        (plane.normal.y >= 0.0f ? kHullMins.y : kHullMaxs.y) * plane.normal.y +
        (plane.normal.z >= 0.0f ? kHullMins.z : kHullMaxs.z) * plane.normal.z;
    return Dot(point, plane.normal) + leading_extent - plane.distance;
}

// Свип AABB против ОДНОГО convex-браша: находит долю пути t, на которой
// бокс впервые оказывается внутри ВСЕХ полупространств браша
// одновременно (вход), и долю, на которой перестаёт (выход). Столкновение
// с этим конкретным брашем есть только если "вход" наступает раньше
// "выхода" — иначе браш как целое не задет, даже если отдельные его
// грани по отдельности выглядели бы препятствием. Тот же алгоритм, что
// в Quake/Source для трассировки бокса против браша.
// dist1/dist2 — расстояния до грани в начале/конце движения (dist1>dist2
// значит движение "внутрь" по этой грани). Это верно и когда грань уже
// нарушена на старте (dist1<0) и продолжает нарушаться дальше (dist2<dist1)
// — типичный случай для широкого hull игрока на наклонной плоскости, где
// "остаточная" глубина проникновения по формуле Минковского постоянна и
// далека от нуля, а не только когда бокс только что коснулся грани.
// Без учёта этого случая (например, простым "continue" при dist1<0 &&
// dist2<0) игрок проваливается сквозь наклонные поверхности — гравитация
// продолжает расти, но упор в поверхность никогда не регистрируется.
bool TraceBrush(const Vec3& start, const Vec3& delta, const CollisionBrush& brush,
                 float& out_fraction, Vec3& out_normal) {
    constexpr float kNegInf = -1e30f;
    float enter_fraction = kNegInf;
    float exit_fraction = 1.0f;
    bool any_entering = false;
    Vec3 enter_normal{0.0f, 0.0f, 0.0f};

    int plane_idx = -1;
    for (const auto& plane : brush.planes) {
        ++plane_idx;
        float dist1 = PlaneDistance(start, plane);
        float dist2 = dist1 + Dot(delta, plane.normal);

        if (DebugTraceEnabled()) {
            std::fprintf(stderr, "  plane[%d] n=(%.4f,%.4f,%.4f) d=%.4f dist1=%.4f dist2=%.4f\n",
                         plane_idx, plane.normal.x, plane.normal.y, plane.normal.z,
                         plane.distance, dist1, dist2);
        }

        if (dist1 > 0.0f && dist2 > 0.0f) {
            if (DebugTraceEnabled()) {
                std::fprintf(stderr, "  -> reject: outside this plane for whole move\n");
            }
            return false;  // всё время движения снаружи этой грани — браш не задет
        }

        if (dist1 > dist2) {
            // Кандидат на "вход" в браш по этой грани.
            float f = (dist1 - kTraceEpsilon) / (dist1 - dist2);
            if (f > enter_fraction) {
                enter_fraction = f;
                enter_normal = plane.normal;
            }
            any_entering = true;
        } else if (dist1 < dist2) {
            // Кандидат на "выход" из браша по этой грани.
            float f = (dist1 + kTraceEpsilon) / (dist1 - dist2);
            if (f < exit_fraction) {
                exit_fraction = f;
            }
        }
        // dist1 == dist2: движение параллельно грани — новой информации нет.
    }

    if (DebugTraceEnabled()) {
        std::fprintf(stderr, "  enter_fraction=%.6f exit_fraction=%.6f any_entering=%d\n",
                     enter_fraction, exit_fraction, any_entering);
    }

    if (!any_entering || enter_fraction > exit_fraction || enter_fraction > 1.0f) {
        return false;
    }
    out_fraction = enter_fraction < 0.0f ? 0.0f : enter_fraction;
    out_normal = enter_normal;
    return true;
}

TraceResult TraceMove(const Vec3& start, const Vec3& delta, const CollisionWorld& world) {
    TraceResult result;
    int brush_idx = -1;
    for (const auto& brush : world.brushes) {
        ++brush_idx;
        float fraction;
        Vec3 normal;
        if (DebugTraceEnabled()) {
            std::fprintf(stderr, "brush[%d]:\n", brush_idx);
        }
        if (TraceBrush(start, delta, brush, fraction, normal) && fraction < result.fraction) {
            result.fraction = fraction;
            result.normal = normal;
            result.hit = true;
            if (DebugTraceEnabled()) {
                std::fprintf(stderr, "  ** best so far: brush[%d] fraction=%.6f normal=(%.4f,%.4f,%.4f)\n",
                             brush_idx, fraction, normal.x, normal.y, normal.z);
            }
        }
    }
    return result;
}

// Портировано по духу из CGameMovement::TryPlayerMove: движение с
// несколькими "бампами" за тик — на каждом столкновении скорость гасится
// вдоль нормали плоскости, остаток времени тика доигрывается в новом
// направлении. Меняет velocity (наружу через ссылку), не только position.
//
// Известное ограничение: если позиция подана "вручную" и оказывается
// заметно (не просто касанием) погружена в реальную геометрию — типично
// около угла, где сходятся несколько граней настоящего браша — свип
// может гасить скорость об разные грани раз за разом, пока она не
// обнулится, и игрок замирает без предупреждения (depenetration/unstuck
// не реализован). Обычный вывод SimulateTick/SimulateRun этого не
// провоцирует — позиция всегда согласована с предыдущим тиком; проблема
// возникает только если координаты для initial_state взяты не из вывода
// симулятора, а подобраны/округлены вручную. См. simulator/README.md.
Vec3 MoveWithCollision(Vec3 position, Vec3& velocity, float dt, const CollisionWorld& world) {
    float time_left = dt;
    for (int bump = 0; bump < kMaxBumps && time_left > 1e-6f; ++bump) {
        Vec3 delta{velocity.x * time_left, velocity.y * time_left, velocity.z * time_left};
        TraceResult trace = TraceMove(position, delta, world);

        position.x += delta.x * trace.fraction;
        position.y += delta.y * trace.fraction;
        position.z += delta.z * trace.fraction;

        if (!trace.hit) {
            break;
        }

        velocity = ClipVelocity(velocity, trace.normal);
        time_left *= (1.0f - trace.fraction);
    }
    return position;
}

// Короткая трассировка вниз от текущей позиции — стоит ли игрок на
// чём-то достаточно пологом, чтобы считаться полом (аналог
// CategorizePosition).
bool CheckGround(const Vec3& position, const CollisionWorld& world) {
    Vec3 probe{0.0f, 0.0f, -kGroundTraceDist};
    TraceResult trace = TraceMove(position, probe, world);
    return trace.hit && trace.fraction < 1.0f && trace.normal.z >= kMinGroundNormalZ;
}

}  // namespace

CollisionWorld MakeFlatGroundWorld(float ground_z) {
    CollisionWorld world;
    CollisionBrush brush;
    brush.planes.push_back({Vec3{0.0f, 0.0f, 1.0f}, ground_z});
    world.brushes.push_back(brush);
    return world;
}

PlayerState SimulateTick(const PlayerState& in,
                          const UserCmd& cmd,
                          const MovementConstants& consts,
                          const CollisionWorld& world) {
    PlayerState out = in;

    out.view_yaw += cmd.mouse_yaw_delta;
    out.view_pitch += cmd.mouse_pitch_delta;

    WishMove wish = ComputeWish(cmd, out.view_yaw, consts);

    if (out.on_ground) {
        ApplyFriction(out, consts);
        GroundAccelerate(out, wish.dir, wish.speed, consts);
        if (cmd.jump) {
            // CheckJumpButton: импульс прыжка, sqrt(2*g*h) — см. комментарий
            // у MovementConstants::jump_height.
            out.velocity.z = std::sqrt(2.0f * consts.sv_gravity * consts.jump_height);
            out.on_ground = false;
        }
    } else {
        AirAccelerate(out, wish.dir, wish.speed, consts);
        out.velocity.z -= consts.sv_gravity * consts.tick_interval;
    }

    out.position = MoveWithCollision(out.position, out.velocity, consts.tick_interval, world);
    out.on_ground = CheckGround(out.position, world);

    return out;
}

std::vector<PlayerState> SimulateRun(const PlayerState& initial,
                                      const std::vector<UserCmd>& cmds,
                                      const MovementConstants& consts,
                                      const CollisionWorld& world) {
    std::vector<PlayerState> trajectory;
    trajectory.reserve(cmds.size() + 1);
    trajectory.push_back(initial);

    PlayerState current = initial;
    for (const auto& cmd : cmds) {
        current = SimulateTick(current, cmd, consts, world);
        trajectory.push_back(current);
    }
    return trajectory;
}
