#pragma semicolon 1
#pragma newdecls required

#include <sourcemod>
#include <sdktools>
#include <cstrike>

public Plugin myinfo = {
    name = "TAS RL Control",
    author = "css-bhop-tas",
    description = "Замкнутый цикл управления одним ботом через файловый IPC с внешним RL-агентом (Python)",
    version = "0.1.0",
};

// Файловый IPC вместо сокета: SourceMod без стороннего extension не умеет
// в сеть, а тянуть непроверенный бинарник в процесс сервера мы не стали.
// Пишем/читаем не каждый тик, а раз в CONTROL_STRIDE — на такой частоте
// (~16 Гц при 66 tick/s) это тот же порядок нагрузки, что уже проверенное
// троттлированное CSV-логирование в tas_playback.sp, зависаний не даёт.
#define CONTROL_STRIDE 4

// Из optimizer/optimize.py: forward_move всегда 0 (направление задаётся
// side+yaw), jump всегда "хочет" быть нажат, но ванильный CheckJumpButton
// требует свежее нажатие каждый раз — держим пульс через тик, как в
// write_inputs_txt. Это единственное, что жёстко зашито, а не отдано агенту:
// иначе пространство действий раздувается без пользы (см. optimize.py).
#define FINISH_Y 8208.0
#define FALL_Z -300.0
#define MAX_EPISODE_TICKS 5940  // 90 секунд при 66 tick/s — страховка от зависшего эпизода

int g_BotClient = -1;
int g_EpisodeTick = 0;
int g_StateSeq = 0;
int g_LastActionSeq = -1;
float g_ViewYaw;
float g_ViewPitch;
float g_ActionSide = 0.0;
float g_ActionYawDelta = 0.0;
bool g_Done = true;  // true = ждём sm_rl_reset, бот не управляется
int g_DoneReason = 0;  // 0=running, 1=finished, 2=fell, 3=timeout

// Инпуты текущего эпизода (side, yaw_delta, jump) — на finish сбрасываются в
// data/tas_rl/replays/run_<id>.txt в формате data/tas_playback/inputs.txt
// (см. tas_playback.sp), чтобы смотреть реплей его же готовым движком
// проигрывания, не дублируя код воспроизведения здесь.
ArrayList g_ReplayBuffer;
int g_RunCounter = 0;
ConVar g_HostPort;  // идентификатор инстанса в общей таблице (см. rl/dashboard)
char g_BotName[32];

// Фиксировано по номеру инстанса (hostport - 27020), а не случайно — один
// и тот же бот всегда носит одно и то же имя между рестартами сервера.
// За пределами списка (>10 инстансов) — просто Bhopper-N, без краша.
char g_BotNames[][] = {
    "Turbo", "Nitro", "Rocket", "Blitz", "Comet",
    "Zoomer", "Warp", "Flash", "Momentum", "Vortex"
};

void GetBotName(char[] buffer, int maxlen) {
    int idx = g_HostPort.IntValue - 27021;  // 0-based номер инстанса
    if (idx >= 0 && idx < sizeof(g_BotNames)) {
        strcopy(buffer, maxlen, g_BotNames[idx]);
    } else {
        Format(buffer, maxlen, "Bhopper-%d", idx + 1);
    }
}

public void OnPluginStart() {
    RegAdminCmd("sm_rl_reset", Command_Reset, ADMFLAG_ROOT,
        "Создать (если нет) и телепортировать RL-бота на start.txt, начать новый эпизод");
    RegAdminCmd("sm_rl_stop", Command_Stop, ADMFLAG_ROOT, "Кикнуть RL-бота");
    RegAdminCmd("sm_rl_top", Command_Top, ADMFLAG_ROOT,
        "sm_rl_top [n] — топ-N финишей бота по времени (данные из data/tas_rl/runs.csv)");
    RegAdminCmd("sm_rl_replay", Command_Replay, ADMFLAG_ROOT,
        "sm_rl_replay <id> — проиграть сохранённый забег (id из sm_rl_top) через tas_playback");

    g_ReplayBuffer = new ArrayList(3);
    g_RunCounter = CountCsvLines();
    g_HostPort = FindConVar("hostport");
    GetBotName(g_BotName, sizeof(g_BotName));
}

int CountCsvLines() {
    char path[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, path, sizeof(path), "data/tas_rl/runs.csv");
    if (!FileExists(path)) {
        return 0;
    }
    File file = OpenFile(path, "r");
    if (file == null) {
        return 0;
    }
    int count = 0;
    char line[128];
    while (!file.EndOfFile() && file.ReadLine(line, sizeof(line))) {
        if (line[0] != '\0') {
            count++;
        }
    }
    delete file;
    return count;
}

public void OnPluginEnd() {
    if (g_BotClient != -1 && IsClientInGame(g_BotClient)) {
        KickClient(g_BotClient, "TAS RL Control plugin unloading");
    }
    g_BotClient = -1;
}

bool LoadStartPosition(float origin[3], float angles[3]) {
    char path[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, path, sizeof(path), "data/tas_rl/start.txt");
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

public Action Command_Reset(int client, int args) {
    float origin[3], angles[3];
    if (!LoadStartPosition(origin, angles)) {
        ReplyToCommand(client, "[tas_rl] Нет data/tas_rl/start.txt.");
        return Plugin_Handled;
    }

    if (g_BotClient == -1 || !IsClientInGame(g_BotClient)) {
        g_BotClient = CreateFakeClient(g_BotName);
        if (g_BotClient == 0) {
            g_BotClient = -1;
            ReplyToCommand(client, "[tas_rl] CreateFakeClient не удался.");
            return Plugin_Handled;
        }
        CS_SwitchTeam(g_BotClient, CS_TEAM_T);
        CS_RespawnPlayer(g_BotClient);
        // См. tas_playback.sp: без этого падение убивает бота посреди
        // эпизода, и он просто зависает трупом до сброса.
        SetEntProp(g_BotClient, Prop_Data, "m_takedamage", 0);
    }

    TeleportEntity(g_BotClient, origin, angles, NULL_VECTOR);
    float zero[3] = {0.0, 0.0, 0.0};
    SetEntPropVector(g_BotClient, Prop_Data, "m_vecVelocity", zero);
    SetEntPropVector(g_BotClient, Prop_Data, "m_vecBaseVelocity", zero);

    g_ViewYaw = angles[1];
    g_ViewPitch = angles[0];
    g_EpisodeTick = 0;
    g_ActionSide = 0.0;
    g_ActionYawDelta = 0.0;
    g_LastActionSeq = -1;
    g_Done = false;
    g_ReplayBuffer.Clear();

    WriteState(0);  // reason=0 (running) — сразу дать Python свежий tick=0

    ReplyToCommand(client, "[tas_rl] Эпизод начат.");
    return Plugin_Handled;
}

public Action Command_Stop(int client, int args) {
    if (g_BotClient != -1 && IsClientInGame(g_BotClient)) {
        KickClient(g_BotClient, "TAS RL Control stopped");
    }
    g_BotClient = -1;
    g_Done = true;
    ReplyToCommand(client, "[tas_rl] Остановлено.");
    return Plugin_Handled;
}

public Action OnPlayerRunCmd(int client, int &buttons, int &impulse,
                              float vel[3], float angles[3], int &weapon) {
    if (client != g_BotClient || g_Done) {
        return Plugin_Continue;
    }

    if (g_EpisodeTick % CONTROL_STRIDE == 0) {
        ReadAction();
    }

    // forward_move всегда 0 — направление полностью задаётся side+yaw (см.
    // optimizer/optimize.py: cmds_from_vector). max_speed — как в
    // tas_playback.sp: vel[] в OnPlayerRunCmd это реальные unit/s, а
    // g_ActionSide приходит от агента как доля -1..1.
    float max_speed = 250.0;
    vel[0] = 0.0;
    vel[1] = g_ActionSide * max_speed;

    g_ViewYaw += g_ActionYawDelta;
    angles[0] = g_ViewPitch;
    angles[1] = g_ViewYaw;

    // Пульс через тик — ванильный CheckJumpButton требует свежее нажатие
    // каждый раз, "держать зажатым" прыгает только один раз (см.
    // tas_playback.sp и write_inputs_txt в optimize.py).
    bool jumping = (g_EpisodeTick % 2 == 0);
    if (jumping) {
        buttons |= IN_JUMP;
    }

    float replayRow[3];
    replayRow[0] = g_ActionSide;
    replayRow[1] = g_ActionYawDelta;
    replayRow[2] = jumping ? 1.0 : 0.0;
    g_ReplayBuffer.PushArray(replayRow);

    g_EpisodeTick++;
    CheckTermination();

    if (g_EpisodeTick % CONTROL_STRIDE == 0 || g_Done) {
        WriteState(g_Done ? g_DoneReason : 0);
    }

    return Plugin_Changed;
}

void CheckTermination() {
    if (g_BotClient == -1 || !IsClientInGame(g_BotClient)) {
        return;
    }
    float origin[3];
    GetClientAbsOrigin(g_BotClient, origin);

    if (origin[1] >= FINISH_Y) {
        g_Done = true;
        g_DoneReason = 1;
        PrintTimerResult("финишировал");
        SaveReplay();
    } else if (origin[2] < FALL_Z) {
        g_Done = true;
        g_DoneReason = 2;
        PrintTimerResult("упал (не доехал)");
    } else if (g_EpisodeTick >= MAX_EPISODE_TICKS) {
        g_Done = true;
        g_DoneReason = 3;
        PrintTimerResult("не уложился в лимит");
    }
}

// shavit-core.sp гейтит весь свой таймер (CanStartTimer, OnPlayerRunCmd и
// т.д.) через IsFakeClient — принципиально, это защита от подделки рекордов
// ботами, а не то, что стоит патчить в нескольких файлах ради косметики.
// Тик считаем сами (g_EpisodeTick с начала эпизода при 66 tick/s), формат
// вывода — тот же "M:SS.mmm", что и у обычного shavit-таймера.
void PrintTimerResult(const char[] verb) {
    float totalSeconds = float(g_EpisodeTick) / 66.0;
    int minutes = RoundToFloor(totalSeconds / 60.0);
    float remSeconds = totalSeconds - float(minutes) * 60.0;
    // PrintToServer уходит только в консоль сервера — сам игрок в игре его
    // не видит. Нужен именно чат, как у обычного таймера shavit.
    PrintToChatAll("[TAS RL] %s %s за %d:%06.3f (тик %d)", g_BotName, verb, minutes, remSeconds, g_EpisodeTick);
    PrintToServer("[tas_rl] %s %s за %d:%06.3f (тик %d)", g_BotName, verb, minutes, remSeconds, g_EpisodeTick);
}

// Пишем во временный файл и переименовываем — атомарно на одном томе,
// чтобы Python никогда не прочитал наполовину записанную строку (в
// отличие от синхронного опроса на каждый тик, здесь гонка реальна:
// частота записи и опроса не синхронизированы).
void WriteState(int reason) {
    if (g_BotClient == -1 || !IsClientInGame(g_BotClient)) {
        return;
    }
    float origin[3], velocity[3];
    GetClientAbsOrigin(g_BotClient, origin);
    GetEntPropVector(g_BotClient, Prop_Data, "m_vecVelocity", velocity);
    int onGround = (GetEntityFlags(g_BotClient) & FL_ONGROUND) ? 1 : 0;

    g_StateSeq++;

    char tmpPath[PLATFORM_MAX_PATH], finalPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, tmpPath, sizeof(tmpPath), "data/tas_rl/state.tmp");
    BuildPath(Path_SM, finalPath, sizeof(finalPath), "data/tas_rl/state.txt");

    File file = OpenFile(tmpPath, "w");
    if (file == null) {
        return;
    }
    file.WriteLine("%d,%d,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%d,%d,%s",
        g_StateSeq, g_EpisodeTick, origin[0], origin[1], origin[2],
        velocity[0], velocity[1], velocity[2], g_ViewYaw, onGround, reason, g_BotName);
    delete file;

    RenameFile(finalPath, tmpPath);
}

// Формат action.txt: "seq side_move yaw_delta" — одна строка, перезаписывается
// целиком Python-стороной (тоже через tmp+rename, см. rl/env.py).
void ReadAction() {
    char path[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, path, sizeof(path), "data/tas_rl/action.txt");
    if (!FileExists(path)) {
        return;
    }
    File file = OpenFile(path, "r");
    if (file == null) {
        return;
    }
    char line[128];
    if (file.ReadLine(line, sizeof(line))) {
        char parts[3][32];
        if (ExplodeString(line, " ", parts, sizeof(parts), sizeof(parts[])) >= 3) {
            int seq = StringToInt(parts[0]);
            // Новее последнего применённого — иначе держим предыдущее
            // действие (агент не всегда успевает ответить к следующему
            // контрольному тику, лучше повторить старое, чем дёрнуть в 0).
            if (seq > g_LastActionSeq) {
                g_LastActionSeq = seq;
                g_ActionSide = StringToFloat(parts[1]);
                g_ActionYawDelta = StringToFloat(parts[2]);
            }
        }
    }
    delete file;
}

// Дублирует формат data/tas_playback/inputs.txt ("forward side yaw_delta
// pitch_delta jump duck"), чтобы забег можно было проиграть готовым
// движком tas_playback.sp (см. Command_Replay) без своего плеера.
void SaveReplay() {
    g_RunCounter++;
    int runId = g_RunCounter;

    char replayPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, replayPath, sizeof(replayPath), "data/tas_rl/replays/run_%d.txt", runId);

    File file = OpenFile(replayPath, "w");
    if (file == null) {
        // Каталог data/tas_rl/replays/ мог не существовать — создаём и пробуем ещё раз.
        char dirPath[PLATFORM_MAX_PATH];
        BuildPath(Path_SM, dirPath, sizeof(dirPath), "data/tas_rl/replays");
        CreateDirectory(dirPath, 511);
        file = OpenFile(replayPath, "w");
        if (file == null) {
            return;
        }
    }

    int len = g_ReplayBuffer.Length;
    for (int i = 0; i < len; i++) {
        float row[3];
        g_ReplayBuffer.GetArray(i, row);
        file.WriteLine("0.000000 %.6f %.6f 0.000000 %d 0", row[0], row[1], RoundToNearest(row[2]));
    }
    delete file;

    char csvPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, csvPath, sizeof(csvPath), "data/tas_rl/runs.csv");
    File csv = OpenFile(csvPath, "a");
    if (csv != null) {
        csv.WriteLine("%d,%d,%.3f,%d,%d,%s", runId, g_EpisodeTick, float(g_EpisodeTick) / 66.0,
            GetTime(), g_HostPort.IntValue, g_BotName);
        delete csv;
    }
}

public Action Command_Top(int client, int args) {
    int n = 10;
    if (args >= 1) {
        char arg[16];
        GetCmdArg(1, arg, sizeof(arg));
        n = StringToInt(arg);
    }

    char csvPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, csvPath, sizeof(csvPath), "data/tas_rl/runs.csv");
    File file = OpenFile(csvPath, "r");
    if (file == null) {
        ReplyToCommand(client, "[tas_rl] Пока нет ни одного законченного забега.");
        return Plugin_Handled;
    }

    // [тики, id] — сортировка по первой ячейке даёт сортировку по тикам (=времени).
    ArrayList rows = new ArrayList(2);
    char line[128];
    while (!file.EndOfFile() && file.ReadLine(line, sizeof(line))) {
        char parts[3][32];
        if (ExplodeString(line, ",", parts, sizeof(parts), sizeof(parts[])) < 3) {
            continue;
        }
        int row[2];
        row[0] = StringToInt(parts[1]);  // ticks
        row[1] = StringToInt(parts[0]);  // id
        rows.PushArray(row);
    }
    delete file;

    rows.SortCustom(SortByTicksAscending);

    ReplyToCommand(client, "[tas_rl] Топ-%d забегов:", n);
    int shown = (rows.Length < n) ? rows.Length : n;
    for (int i = 0; i < shown; i++) {
        int row[2];
        rows.GetArray(i, row);
        int ticks = row[0];
        int id = row[1];
        float totalSeconds = float(ticks) / 66.0;
        int minutes = RoundToFloor(totalSeconds / 60.0);
        float remSeconds = totalSeconds - float(minutes) * 60.0;
        ReplyToCommand(client, "  #%d  id=%d  %d:%06.3f", i + 1, id, minutes, remSeconds);
    }
    delete rows;
    return Plugin_Handled;
}

public int SortByTicksAscending(int index1, int index2, Handle array, Handle hndl) {
    ArrayList list = view_as<ArrayList>(array);
    int row1[2], row2[2];
    list.GetArray(index1, row1);
    list.GetArray(index2, row2);
    return row1[0] - row2[0];
}

public Action Command_Replay(int client, int args) {
    if (args < 1) {
        ReplyToCommand(client, "[tas_rl] Использование: sm_rl_replay <id> (id из sm_rl_top)");
        return Plugin_Handled;
    }
    char arg[16];
    GetCmdArg(1, arg, sizeof(arg));
    int id = StringToInt(arg);

    char srcPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, srcPath, sizeof(srcPath), "data/tas_rl/replays/run_%d.txt", id);
    if (!FileExists(srcPath)) {
        ReplyToCommand(client, "[tas_rl] Нет забега с id=%d.", id);
        return Plugin_Handled;
    }

    char dstPath[PLATFORM_MAX_PATH];
    BuildPath(Path_SM, dstPath, sizeof(dstPath), "data/tas_playback/inputs.txt");

    File src = OpenFile(srcPath, "r");
    File dst = OpenFile(dstPath, "w");
    if (src == null || dst == null) {
        ReplyToCommand(client, "[tas_rl] Не удалось скопировать реплей в tas_playback/inputs.txt.");
        delete src;
        delete dst;
        return Plugin_Handled;
    }
    char line[128];
    while (!src.EndOfFile() && src.ReadLine(line, sizeof(line))) {
        dst.WriteLine("%s", line);
    }
    delete src;
    delete dst;

    // data/tas_playback/start.txt уже указывает на тот же старт курса, что
    // и наш data/tas_rl/start.txt — переиспользуем готовый движок
    // проигрывания вместо своего (см. tas_playback.sp: Command_SpawnBot).
    ServerCommand("sm_tas_spawn");
    ReplyToCommand(client, "[tas_rl] Проигрываю забег id=%d через tas_playback.", id);
    return Plugin_Handled;
}

public void OnClientDisconnect(int client) {
    if (client == g_BotClient) {
        g_BotClient = -1;
        g_Done = true;
    }
}
