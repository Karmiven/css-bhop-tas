#pragma semicolon 1
#pragma newdecls required

#include <sourcemod>
#include <sdktools>
#include <cstrike>

public Plugin myinfo = {
    name = "TAS Playback",
    author = "css-bhop-tas",
    description = "Проигрывает заранее посчитанную последовательность инпутов на fake client(ах)",
    version = "0.2.0",
};

// Формат строки inputs*.txt: "forward side yaw_delta pitch_delta jump duck"
// (см. README.md этой папки и optimizer/optimize.py: write_inputs_txt).
// CS:S жёстко ограничена 32 слотами движком (в отличие от CS:GO/CS2) — это
// физический потолок, не настройка. 31 = 32 минус слот для живого игрока.
#define MAX_TAS_BOTS 31

ArrayList g_Inputs[MAX_TAS_BOTS];
int g_BotClient[MAX_TAS_BOTS] = {-1, ...};
int g_CurrentTick[MAX_TAS_BOTS];
float g_ViewYaw[MAX_TAS_BOTS];
float g_ViewPitch[MAX_TAS_BOTS];
File g_LogFile[MAX_TAS_BOTS];
ConVar g_SvMaxspeed;

public void OnPluginStart() {
    RegAdminCmd("sm_tas_spawn", Command_SpawnBot, ADMFLAG_ROOT,
        "Заспавнить одного TAS-бота на data/tas_playback/inputs.txt. Старт — из start.txt, если есть, иначе из позиции вызвавшего админа");
    RegAdminCmd("sm_tas_spawn_multi", Command_SpawnMulti, ADMFLAG_ROOT,
        "sm_tas_spawn_multi <count> — заспавнить несколько ботов (визуализация): бот i читает inputs_<i>.txt, при отсутствии — общий inputs.txt. Все стартуют из start.txt");
    RegAdminCmd("sm_tas_stop", Command_StopBot, ADMFLAG_ROOT,
        "Кикнуть всех TAS-ботов и остановить проигрывание");
    RegAdminCmd("sm_tas_debug", Command_Debug, ADMFLAG_ROOT,
        "Показать alive/team/movetype/flags текущих TAS-ботов");
    g_SvMaxspeed = FindConVar("sv_maxspeed");
}

// Без этого выгрузка/перезагрузка плагина (sm plugins reload — обычный
// способ подхватить новый inputs.txt) теряет ссылки g_BotClient[], а сами
// боты остаются висеть в игре навсегда: заспавненные боты накапливались
// на сервере с каждым тестовым прогоном.
public void OnPluginEnd() {
    KickAllBots("TAS Playback plugin unloading");
}

void KickAllBots(const char[] reason) {
    for (int i = 0; i < MAX_TAS_BOTS; i++) {
        if (g_BotClient[i] != -1 && IsClientInGame(g_BotClient[i])) {
            KickClient(g_BotClient[i], reason);
        }
        g_BotClient[i] = -1;
        CloseLogFile(i);
    }
}

public Action Command_Debug(int client, int args) {
    bool any = false;
    for (int i = 0; i < MAX_TAS_BOTS; i++) {
        if (g_BotClient[i] == -1 || !IsClientInGame(g_BotClient[i])) {
            continue;
        }
        any = true;
        int moveType = GetEntityMoveType(g_BotClient[i]);
        int flags = GetEntityFlags(g_BotClient[i]);
        int team = GetClientTeam(g_BotClient[i]);
        bool alive = IsPlayerAlive(g_BotClient[i]);
        float origin[3];
        GetClientAbsOrigin(g_BotClient[i], origin);
        ReplyToCommand(client, "[tas_playback] bot[%d] tick=%d alive=%d team=%d movetype=%d flags=%d frozen=%d origin=(%.2f %.2f %.2f)",
            i, g_CurrentTick[i], alive, team, moveType, flags, (flags & FL_FROZEN) ? 1 : 0,
            origin[0], origin[1], origin[2]);
    }
    if (!any) {
        ReplyToCommand(client, "[tas_playback] Ни один бот не заспавнен.");
    }
    return Plugin_Handled;
}

public void OnMapStart() {
    LoadInputsFile(0, "inputs.txt");
}

// slot — индекс бота (0..MAX_TAS_BOTS-1), file_name — имя файла в data/tas_playback/.
bool LoadInputsFile(int slot, const char[] file_name) {
    if (g_Inputs[slot] != null) {
        delete g_Inputs[slot];
    }
    // 6 float-полей на тик: forward, side, yaw_delta, pitch_delta, jump, duck
    // (jump/duck хранятся как 0.0/1.0 — ArrayList здесь однороден по float).
    g_Inputs[slot] = new ArrayList(6);

    char path[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, path, sizeof(path), "data/tas_playback/%s", file_name);

    if (!FileExists(path)) {
        return false;
    }

    File file = OpenFile(path, "r");
    if (file == null) {
        return false;
    }

    char line[128];
    while (!file.EndOfFile() && file.ReadLine(line, sizeof(line))) {
        char parts[6][32];
        int count = ExplodeString(line, " ", parts, sizeof(parts), sizeof(parts[]));
        if (count < 6) {
            continue;  // пустая строка в конце файла и т.п.
        }

        float row[6];
        row[0] = StringToFloat(parts[0]);  // forward
        row[1] = StringToFloat(parts[1]);  // side
        row[2] = StringToFloat(parts[2]);  // yaw_delta
        row[3] = StringToFloat(parts[3]);  // pitch_delta
        row[4] = StringToInt(parts[4]) != 0 ? 1.0 : 0.0;  // jump
        row[5] = StringToInt(parts[5]) != 0 ? 1.0 : 0.0;  // duck
        g_Inputs[slot].PushArray(row);
    }
    delete file;

    PrintToServer("[tas_playback] bot[%d]: загружено %d тиков из %s", slot, g_Inputs[slot].Length, path);
    return g_Inputs[slot].Length > 0;
}

// Формат data/tas_playback/start.txt: одна строка "x y z yaw pitch".
// Нужен, чтобы запускать sm_tas_spawn с консоли сервера/RCON (там нет
// клиента, чью позицию можно было бы взять) — оптимизатор задаёт
// стартовую точку сегмента явно, а не полагается на то, где стоит админ.
bool LoadStartPosition(float origin[3], float angles[3]) {
    char path[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, path, sizeof(path), "data/tas_playback/start.txt");
    if (!FileExists(path)) {
        return false;
    }

    File file = OpenFile(path, "r");
    if (file == null) {
        return false;
    }

    bool ok = false;
    char line[128];
    if (file.ReadLine(line, sizeof(line))) {
        char parts[5][32];
        if (ExplodeString(line, " ", parts, sizeof(parts), sizeof(parts[])) >= 5) {
            origin[0] = StringToFloat(parts[0]);
            origin[1] = StringToFloat(parts[1]);
            origin[2] = StringToFloat(parts[2]);
            angles[1] = StringToFloat(parts[3]);  // yaw
            angles[0] = StringToFloat(parts[4]);  // pitch
            angles[2] = 0.0;
            ok = true;
        }
    }
    delete file;
    return ok;
}

public Action Command_SpawnBot(int client, int args) {
    if (!LoadInputsFile(0, "inputs.txt")) {
        ReplyToCommand(client, "[tas_playback] inputs.txt не загружен или пуст.");
        return Plugin_Handled;
    }

    KickAllBots("restarting TAS run");

    float origin[3], angles[3];
    bool from_file = LoadStartPosition(origin, angles);
    if (!from_file) {
        if (!(0 < client <= MaxClients)) {
            ReplyToCommand(client, "[tas_playback] Нет data/tas_playback/start.txt, а команда вызвана не из игры — неоткуда взять стартовую позицию.");
            return Plugin_Handled;
        }
        GetClientAbsOrigin(client, origin);
        GetClientEyeAngles(client, angles);
    }

    if (!SpawnOne(0, origin, angles)) {
        ReplyToCommand(client, "[tas_playback] CreateFakeClient не удался.");
        return Plugin_Handled;
    }

    ReplyToCommand(client, "[tas_playback] Бот заспавнен (старт: %s), проигрывание %d тиков начато.",
        from_file ? "start.txt" : "позиция админа", g_Inputs[0].Length);
    return Plugin_Handled;
}

public Action Command_SpawnMulti(int client, int args) {
    if (args < 1) {
        ReplyToCommand(client, "[tas_playback] Использование: sm_tas_spawn_multi <count>");
        return Plugin_Handled;
    }
    char arg[16];
    GetCmdArg(1, arg, sizeof(arg));
    int count = StringToInt(arg);
    if (count < 1 || count > MAX_TAS_BOTS) {
        ReplyToCommand(client, "[tas_playback] count должен быть от 1 до %d.", MAX_TAS_BOTS);
        return Plugin_Handled;
    }

    float origin[3], angles[3];
    bool from_file = LoadStartPosition(origin, angles);
    if (!from_file) {
        if (!(0 < client <= MaxClients)) {
            ReplyToCommand(client, "[tas_playback] Нет data/tas_playback/start.txt, а команда вызвана не из игры — неоткуда взять стартовую позицию.");
            return Plugin_Handled;
        }
        GetClientAbsOrigin(client, origin);
        GetClientEyeAngles(client, angles);
    }

    KickAllBots("restarting TAS run");

    int spawned = 0;
    for (int i = 0; i < count; i++) {
        char file_name[32];
        Format(file_name, sizeof(file_name), "inputs_%d.txt", i);
        // Индивидуального файла может не быть (напр. видим меньше кандидатов,
        // чем запросили) — тогда бот проигрывает общий inputs.txt.
        if (!LoadInputsFile(i, file_name)) {
            if (!LoadInputsFile(i, "inputs.txt")) {
                continue;
            }
        }
        if (SpawnOne(i, origin, angles)) {
            spawned++;
        }
    }

    ReplyToCommand(client, "[tas_playback] Заспавнено %d/%d ботов (старт: %s).",
        spawned, count, from_file ? "start.txt" : "позиция админа");
    return Plugin_Handled;
}

bool SpawnOne(int slot, const float origin[3], const float angles[3]) {
    g_BotClient[slot] = CreateFakeClient("TAS_bot");
    if (g_BotClient[slot] == 0) {
        g_BotClient[slot] = -1;
        return false;
    }

    CS_SwitchTeam(g_BotClient[slot], CS_TEAM_T);
    CS_RespawnPlayer(g_BotClient[slot]);
    TeleportEntity(g_BotClient[slot], origin, angles, NULL_VECTOR);

    // Обычный (не заскриптованный) урон от падения на скорости всё ещё
    // применяется к боту как к любому игроку — прогон, погибший на
    // середине трассы, просто замирает трупом на весь остаток тиков.
    // Для проигрывания заранее посчитанных инпутов смерть посреди
    // прохождения не нужна ни при каких обстоятельствах.
    SetEntProp(g_BotClient[slot], Prop_Data, "m_takedamage", 0);

    // sm_autobhop (bhoptimer) не работает на fake client — ReplicateToClient
    // кидает исключение для ботов. Вместо него jump в inputs*.txt уже
    // приходит импульсом через тик (см. optimizer/optimize.py:
    // write_inputs_txt) — ванильный CheckJumpButton требует новое нажатие
    // каждый раз, простое "держать зажатым" прыгает только один раз.

    g_ViewPitch[slot] = angles[0];
    g_ViewYaw[slot] = angles[1];
    g_CurrentTick[slot] = 0;

    OpenLogFile(slot);
    return true;
}

public Action Command_StopBot(int client, int args) {
    KickAllBots("TAS playback stopped");
    ReplyToCommand(client, "[tas_playback] Остановлено.");
    return Plugin_Handled;
}

void OpenLogFile(int slot) {
    CloseLogFile(slot);
    char path[PLATFORM_MAX_PATH];
    if (slot == 0) {
        BuildPath(Path_SM, path, sizeof(path), "data/tas_playback/last_run.csv");
    } else {
        BuildPath(Path_SM, path, sizeof(path), "data/tas_playback/last_run_%d.csv", slot);
    }
    g_LogFile[slot] = OpenFile(path, "w");
    if (g_LogFile[slot] != null) {
        g_LogFile[slot].WriteLine("tick,pos_x,pos_y,pos_z,vel_x,vel_y,vel_z,on_ground");
    }
}

void CloseLogFile(int slot) {
    if (g_LogFile[slot] != null) {
        delete g_LogFile[slot];
    }
}

int SlotForClient(int client) {
    for (int i = 0; i < MAX_TAS_BOTS; i++) {
        if (g_BotClient[i] == client) {
            return i;
        }
    }
    return -1;
}

public Action OnPlayerRunCmd(int client, int &buttons, int &impulse,
                              float vel[3], float angles[3], int &weapon) {
    int slot = SlotForClient(client);
    if (slot == -1 || g_Inputs[slot] == null) {
        return Plugin_Continue;
    }

    if (g_CurrentTick[slot] >= g_Inputs[slot].Length) {
        // Инпуты закончились — останавливаем бота на месте, а не даём
        // ему продолжать по инерции с последним заданным вводом.
        vel[0] = 0.0;
        vel[1] = 0.0;
        buttons = 0;
        return Plugin_Changed;
    }

    float row[6];
    g_Inputs[slot].GetArray(g_CurrentTick[slot], row);

    // inputs*.txt хранит forward/side как долю от sv_maxspeed (-1..1, см.
    // optimizer/optimize.py: cmds_from_vector), а не в игровых unit/s —
    // тот же формат, что и initial_state в simulator/ (ComputeWish там
    // умножает на consts.sv_maxspeed). У engine же vel[]/OnPlayerRunCmd —
    // это уже реальные unit/s (as-is из usercmd), так что без умножения
    // на sv_maxspeed команда получается в ~320 раз слабее нужной — бот
    // топчется на месте вместо движения.
    float max_speed = g_SvMaxspeed.FloatValue;
    vel[0] = row[0] * max_speed;  // forward_move
    vel[1] = row[1] * max_speed;  // side_move

    // Симулятор хранит view_yaw/pitch как накопленную величину
    // (view_yaw += mouse_yaw_delta за тик) — здесь то же самое, чтобы
    // inputs*.txt интерпретировался одинаково в обеих системах.
    g_ViewYaw[slot] += row[2];
    g_ViewPitch[slot] += row[3];
    angles[0] = g_ViewPitch[slot];
    angles[1] = g_ViewYaw[slot];

    if (row[4] > 0.0) {
        buttons |= IN_JUMP;
    }
    if (row[5] > 0.0) {
        buttons |= IN_DUCK;
    }

    LogTickState(slot);

    g_CurrentTick[slot]++;
    return Plugin_Changed;
}

// Каждый бот пишет свой лог каждый тик — с популяцией под 31 бота это
// тысячи синхронных записей на диск за один прогон и заметно грузит
// движок (наблюдалось зависание сервера при массовом sm_tas_spawn_multi).
// Раз в LOG_TICK_STRIDE тиков достаточно для отслеживания прогресса.
#define LOG_TICK_STRIDE 4

void LogTickState(int slot) {
    if (g_LogFile[slot] == null || g_CurrentTick[slot] % LOG_TICK_STRIDE != 0) {
        return;
    }
    float origin[3], velocity[3];
    GetClientAbsOrigin(g_BotClient[slot], origin);
    GetEntPropVector(g_BotClient[slot], Prop_Data, "m_vecVelocity", velocity);
    int onGround = (GetEntityFlags(g_BotClient[slot]) & FL_ONGROUND) ? 1 : 0;

    g_LogFile[slot].WriteLine("%d,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%d",
        g_CurrentTick[slot], origin[0], origin[1], origin[2],
        velocity[0], velocity[1], velocity[2], onGround);
}

public void OnClientDisconnect(int client) {
    int slot = SlotForClient(client);
    if (slot != -1) {
        g_BotClient[slot] = -1;
        CloseLogFile(slot);
    }
}
