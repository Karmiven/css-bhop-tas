#include <algorithm>
#include <cmath>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>

#include "json_lite.h"
#include "movement.h"

// Без аргументов: встроенный демо-тест "прыжок + страф на плоскости" (см.
// README.md, этап 2). С аргументами: sim_cli input.json [collision.json] —
// первый формат см. ниже (используется optimizer/ через subprocess),
// второй — необязательный collision.json из bsp-parser/ (без него мир —
// плоский пол, как и в демо-тесте).

namespace {

constexpr float kStrafeYawPerTick = 3.0f;  // градусов/тик при страфе в демо-тесте

Vec3 ParseVec3(const JsonValue& value) {
    if (value.type != JsonValue::Type::Array || value.array_value.size() != 3) {
        throw std::runtime_error("ожидался массив [x, y, z]");
    }
    return {
        static_cast<float>(value.array_value[0].AsNumber()),
        static_cast<float>(value.array_value[1].AsNumber()),
        static_cast<float>(value.array_value[2].AsNumber()),
    };
}

JsonValue Vec3ToJson(const Vec3& v) {
    JsonValue arr = JsonValue::MakeArray();
    arr.Push(JsonValue::MakeNumber(v.x));
    arr.Push(JsonValue::MakeNumber(v.y));
    arr.Push(JsonValue::MakeNumber(v.z));
    return arr;
}

PlayerState ParseInitialState(const JsonValue& obj) {
    PlayerState state;
    if (obj.Has("position")) state.position = ParseVec3(obj["position"]);
    if (obj.Has("velocity")) state.velocity = ParseVec3(obj["velocity"]);
    state.view_yaw = static_cast<float>(obj.GetNumber("view_yaw", 0.0));
    state.view_pitch = static_cast<float>(obj.GetNumber("view_pitch", 0.0));
    state.on_ground = obj.GetBool("on_ground", true);
    return state;
}

// Позволяет optimizer/ передавать константы стенда (server.cfg) вместо
// значений по умолчанию из movement.h — нужно для калибровки.
void ApplyConstsOverrides(MovementConstants& consts, const JsonValue& obj) {
    consts.sv_gravity = static_cast<float>(obj.GetNumber("sv_gravity", consts.sv_gravity));
    consts.sv_airaccelerate = static_cast<float>(obj.GetNumber("sv_airaccelerate", consts.sv_airaccelerate));
    consts.sv_accelerate = static_cast<float>(obj.GetNumber("sv_accelerate", consts.sv_accelerate));
    consts.sv_friction = static_cast<float>(obj.GetNumber("sv_friction", consts.sv_friction));
    consts.sv_maxspeed = static_cast<float>(obj.GetNumber("sv_maxspeed", consts.sv_maxspeed));
    consts.sv_stopspeed = static_cast<float>(obj.GetNumber("sv_stopspeed", consts.sv_stopspeed));
    consts.jump_height = static_cast<float>(obj.GetNumber("jump_height", consts.jump_height));
    consts.tick_interval = static_cast<float>(obj.GetNumber("tick_interval", consts.tick_interval));
}

std::vector<UserCmd> ParseCmds(const JsonValue& arr) {
    if (arr.type != JsonValue::Type::Array) {
        throw std::runtime_error("поле \"cmds\" должно быть массивом");
    }
    std::vector<UserCmd> cmds;
    cmds.reserve(arr.array_value.size());
    for (const auto& item : arr.array_value) {
        UserCmd cmd;
        cmd.forward_move = static_cast<float>(item.GetNumber("forward_move", 0.0));
        cmd.side_move = static_cast<float>(item.GetNumber("side_move", 0.0));
        cmd.mouse_yaw_delta = static_cast<float>(item.GetNumber("mouse_yaw_delta", 0.0));
        cmd.mouse_pitch_delta = static_cast<float>(item.GetNumber("mouse_pitch_delta", 0.0));
        cmd.jump = item.GetBool("jump", false);
        cmd.duck = item.GetBool("duck", false);
        cmds.push_back(cmd);
    }
    return cmds;
}

// Формат collision.json — см. bsp-parser/README.md:
// {"map": "...", "brushes": [{"planes": [{"normal": [x,y,z], "distance": d}, ...]}, ...]}
// Плоскости сгруппированы по брашам: браш — это ПЕРЕСЕЧЕНИЕ своих
// полупространств, а не независимый набор преград (см. movement.h).
CollisionWorld ParseCollisionWorld(const JsonValue& root) {
    CollisionWorld world;
    if (!root.Has("brushes")) {
        throw std::runtime_error("отсутствует поле \"brushes\"");
    }
    const JsonValue& brushes = root["brushes"];
    if (brushes.type != JsonValue::Type::Array) {
        throw std::runtime_error("поле \"brushes\" должно быть массивом");
    }
    for (const auto& brush_item : brushes.array_value) {
        if (!brush_item.Has("planes")) throw std::runtime_error("браш без \"planes\"");
        const JsonValue& planes = brush_item["planes"];
        if (planes.type != JsonValue::Type::Array) {
            throw std::runtime_error("поле \"planes\" должно быть массивом");
        }
        CollisionBrush brush;
        for (const auto& item : planes.array_value) {
            CollisionPlane plane;
            if (!item.Has("normal")) throw std::runtime_error("плоскость без \"normal\"");
            plane.normal = ParseVec3(item["normal"]);
            plane.distance = static_cast<float>(item.GetNumber("distance", 0.0));
            brush.planes.push_back(plane);
        }
        world.brushes.push_back(std::move(brush));
    }
    return world;
}

CollisionWorld LoadCollisionWorld(const std::string& path) {
    std::ifstream file(path);
    if (!file) {
        throw std::runtime_error("не удалось открыть файл коллизий: " + path);
    }
    std::ostringstream buffer;
    buffer << file.rdbuf();
    return ParseCollisionWorld(JsonParser(buffer.str()).Parse());
}

JsonValue StateToJson(int tick, const PlayerState& s) {
    JsonValue obj = JsonValue::MakeObject();
    obj.Set("tick", JsonValue::MakeNumber(tick));
    obj.Set("position", Vec3ToJson(s.position));
    obj.Set("velocity", Vec3ToJson(s.velocity));
    obj.Set("view_yaw", JsonValue::MakeNumber(s.view_yaw));
    obj.Set("view_pitch", JsonValue::MakeNumber(s.view_pitch));
    obj.Set("on_ground", JsonValue::MakeBool(s.on_ground));
    return obj;
}

// Формат входного файла:
// {
//   "initial_state": {"position": [x,y,z], "velocity": [x,y,z],
//                      "view_yaw": 0, "view_pitch": 0, "on_ground": true},
//   "consts": {"sv_gravity": 800, ...},   // необязательно, см. movement.h
//   "cmds": [{"forward_move":0,"side_move":1,"mouse_yaw_delta":-3,
//             "mouse_pitch_delta":0,"jump":true,"duck":false}, ...]
// }
//
// Вывод в stdout: {"trajectory": [...по тикам...], "final": {...}}.
// collision_path — необязательный путь к collision.json из bsp-parser/;
// без него используется плоский пол (см. MakeFlatGroundWorld).
int RunFromFile(const std::string& path, const std::string& collision_path) {
    std::ifstream file(path);
    if (!file) {
        std::cerr << "Не удалось открыть файл: " << path << "\n";
        return 1;
    }
    std::ostringstream buffer;
    buffer << file.rdbuf();

    JsonValue root;
    std::vector<UserCmd> cmds;
    MovementConstants consts;
    PlayerState initial;
    initial.on_ground = true;

    try {
        root = JsonParser(buffer.str()).Parse();
        if (root.Has("consts")) ApplyConstsOverrides(consts, root["consts"]);
        if (root.Has("initial_state")) initial = ParseInitialState(root["initial_state"]);
        if (!root.Has("cmds")) throw std::runtime_error("отсутствует поле \"cmds\"");
        cmds = ParseCmds(root["cmds"]);
    } catch (const std::exception& e) {
        std::cerr << "Ошибка входного файла: " << e.what() << "\n";
        return 1;
    }

    CollisionWorld world;
    try {
        world = collision_path.empty() ? MakeFlatGroundWorld() : LoadCollisionWorld(collision_path);
    } catch (const std::exception& e) {
        std::cerr << "Ошибка файла коллизий: " << e.what() << "\n";
        return 1;
    }

    std::vector<PlayerState> trajectory = SimulateRun(initial, cmds, consts, world);

    JsonValue traj_json = JsonValue::MakeArray();
    for (size_t i = 0; i < trajectory.size(); ++i) {
        traj_json.Push(StateToJson(static_cast<int>(i), trajectory[i]));
    }

    JsonValue result = JsonValue::MakeObject();
    result.Set("trajectory", traj_json);
    result.Set("final", StateToJson(static_cast<int>(trajectory.size()) - 1, trajectory.back()));

    std::cout << result.Dump() << "\n";
    return 0;
}

std::vector<UserCmd> BuildBhopTest(const MovementConstants& consts, int num_jumps) {
    float jump_vz = std::sqrt(2.0f * consts.sv_gravity * consts.jump_height);
    int air_ticks = static_cast<int>(
        std::round(2.0f * jump_vz / (consts.sv_gravity * consts.tick_interval)));
    int half_air = std::max(1, air_ticks / 2);

    std::vector<UserCmd> cmds;
    for (int jump = 0; jump < num_jumps; ++jump) {
        UserCmd ground_cmd;
        ground_cmd.forward_move = 1.0f;
        ground_cmd.jump = true;
        cmds.push_back(ground_cmd);

        for (int tick = 0; tick < air_ticks; ++tick) {
            bool strafe_right = tick < half_air;
            UserCmd cmd;
            cmd.side_move = strafe_right ? 1.0f : -1.0f;
            cmd.mouse_yaw_delta = strafe_right ? -kStrafeYawPerTick : kStrafeYawPerTick;
            cmds.push_back(cmd);
        }
    }
    return cmds;
}

float HorizontalSpeed(const PlayerState& state) {
    return std::sqrt(state.velocity.x * state.velocity.x +
                      state.velocity.y * state.velocity.y);
}

int RunBuiltinDemo() {
    MovementConstants consts;
    CollisionWorld world = MakeFlatGroundWorld();

    PlayerState state;
    state.on_ground = true;

    std::vector<UserCmd> cmds = BuildBhopTest(consts, /*num_jumps=*/6);
    std::vector<PlayerState> trajectory = SimulateRun(state, cmds, consts, world);

    std::cout << std::fixed << std::setprecision(2);
    for (size_t i = 1; i < trajectory.size(); ++i) {
        bool just_landed = trajectory[i].on_ground && !trajectory[i - 1].on_ground;
        if (just_landed) {
            std::cout << "tick " << i << ": приземление, горизонтальная скорость = "
                       << HorizontalSpeed(trajectory[i]) << " u/s\n";
        }
    }

    const PlayerState& final_state = trajectory.back();
    std::cout << "\nитог: " << trajectory.size() - 1 << " тиков, позиция ("
              << final_state.position.x << ", " << final_state.position.y
              << "), горизонтальная скорость " << HorizontalSpeed(final_state)
              << " u/s\n";

    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    if (argc > 1) {
        std::string collision_path = argc > 2 ? argv[2] : "";
        return RunFromFile(argv[1], collision_path);
    }
    return RunBuiltinDemo();
}
