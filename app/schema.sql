-- 应用库结构（第二阶段）
--
-- 与 docs/前后端契约.md 第 3 节逐条对应。改这里必须同步改文档，并且**新增**迁移，
-- 不允许改历史 DDL（doc 第 11 节）。
--
-- 三条硬约束：
-- 1. 所有业务表带 user_id，且所有查询带 user_id 条件（D-5）。
-- 2. 时间统一存 epoch 秒（REAL），与 Event.ts 一致，避免时区换算。
-- 3. 不用 WITHOUT ROWID —— messages_fts 要靠 rowid 做外部内容表。

CREATE TABLE IF NOT EXISTS users (
  id            TEXT PRIMARY KEY,
  email         TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL DEFAULT '',   -- 开发期 demo 用户没有密码
  nickname      TEXT NOT NULL,
  avatar        TEXT,
  status        TEXT NOT NULL DEFAULT 'active',
  created_at    REAL NOT NULL,
  last_login_at REAL
);

CREATE TABLE IF NOT EXISTS auth_sessions (
  token_hash TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  last_seen  REAL NOT NULL,
  ua         TEXT,
  ip         TEXT
);
CREATE INDEX IF NOT EXISTS idx_auth_user ON auth_sessions(user_id);

CREATE TABLE IF NOT EXISTS conversations (
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title      TEXT NOT NULL DEFAULT '新对话',
  city       TEXT,
  archived   INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_user
  ON conversations(user_id, archived, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
  id              TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  seq             INTEGER NOT NULL,
  role            TEXT NOT NULL,                    -- user | assistant
  content         TEXT NOT NULL,
  status          TEXT NOT NULL DEFAULT 'done',     -- running | done | error | stopped
  meta_json       TEXT NOT NULL DEFAULT '{}',
  created_at      REAL NOT NULL,
  UNIQUE(conversation_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, seq);

-- 中文子串检索：trigram 比 unicode61 靠谱得多（后者把整句当一个 token）。
-- 已实测 sqlite 3.49.1 支持；查询词 <3 字时 trigram 无命中，store 侧走 LIKE 兜底。
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  content,
  tokenize='trigram',
  content='messages',
  content_rowid='rowid'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.rowid, old.content);
END;

CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, content)
    VALUES ('delete', old.rowid, old.content);
  INSERT INTO messages_fts(rowid, content) VALUES (new.rowid, new.content);
END;

CREATE TABLE IF NOT EXISTS events (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  run_id          TEXT NOT NULL,
  type            TEXT NOT NULL,
  step            INTEGER NOT NULL DEFAULT 0,
  payload_json    TEXT NOT NULL,
  ts              REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ev_conv ON events(conversation_id, id);

CREATE TABLE IF NOT EXISTS artifacts (
  id              TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  message_id      TEXT REFERENCES messages(id) ON DELETE SET NULL,
  kind            TEXT NOT NULL,
  title           TEXT,
  payload_json    TEXT NOT NULL,
  created_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_art_conv
  ON artifacts(conversation_id, kind, created_at DESC);

-- 路线折线几何的**持久缓存**。
--
-- 为什么不挂在 artifacts 上：几何是**客观数据**（A 点到 B 点这条路长什么样），
-- 与"哪次对话、哪一版方案"无关。同一个起终点被十个会话请求，挂在 artifact 上
-- 就要存十份；挂在这里只存一份，任何历史版本回看都是**零请求、零配额**。
--
-- key 是 ``<kind>|<mode>|<from>|<to>``（见 app/mapview.py 的 geometry_key），
-- 坐标一律已经过 ``fmt()`` 归一 —— 否则 ``30.659800000000004`` 与 ``30.6598``
-- 会是两条记录，同一段路反复烧配额。
--
-- **只存成功**（``ok=True``）。失败结论不落库：配额恢复、网络恢复、Key 换了
-- 之后必须能重试，落库就等于把一次临时故障永久钉死。内存缓存给失败 60 秒，
-- 这里一天都不给。
--
-- ``conversation_id`` 是**归属**，不是主键的一部分：几何仍然全站共用一份，
-- 只是记住"最近是谁在用"。硬删会话时按它清掉，保证删完库里不留残渣。
-- 口径是**最后使用者** —— 会话 A、B 都看过同一段路，这时删 A 会把这条几何
-- 一起清掉，B 下次重新取一次并重新归属（自愈：不裂图、不报错，只是多一次请求）。
CREATE TABLE IF NOT EXISTS route_geometry (
  key           TEXT PRIMARY KEY,
  kind          TEXT NOT NULL DEFAULT '',   -- path | transit
  mode          TEXT NOT NULL DEFAULT '',   -- driving / walking / riding / transit
  origin        TEXT NOT NULL DEFAULT '',   -- "纬度,经度"
  destination   TEXT NOT NULL DEFAULT '',
  payload_json  TEXT NOT NULL,
  bytes         INTEGER NOT NULL DEFAULT 0, -- 落库字节数，用于容量体检
  hits          INTEGER NOT NULL DEFAULT 0, -- 被复用过几次（省了多少次请求）
  conversation_id TEXT NOT NULL DEFAULT '', -- 最后使用它的会话（删会话时按它清）
  created_at    REAL NOT NULL,
  used_at       REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_geom_used ON route_geometry(used_at DESC);
CREATE INDEX IF NOT EXISTS idx_geom_conv ON route_geometry(conversation_id);

CREATE TABLE IF NOT EXISTS citations (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
  tool       TEXT NOT NULL,
  title      TEXT,
  url        TEXT NOT NULL,
  kind       TEXT,
  fetched_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cit_msg ON citations(message_id);

-- 「这张图给用户看过」的记录。**跨轮、跨会话去重靠它**。
--
-- 为什么不能只靠 messages 正文：harness 每轮从当前会话的 assistant 正文种入，
-- 那只能覆盖最近几十条；换一个会话、进程重启、历史被截断，记录就没了 ——
-- 用户看到的正是"新开对话又是那张市民中心"。
--
-- 只记**真的出现在回答正文里**的图（不是工具返回的候选）：工具给了、模型漏抄，
-- 用户其实没看到，下一轮必须还能给。写入点在 app/runs.py 的 run 收尾。
--
-- 指纹三列各管一段：file 是本地文件名（sha1(原图地址)），sha1 是文件字节，
-- a/dhash 是 8×8 感知哈希（换站重压、缩放、浅水印）。origin 只用于"下载前"
-- 跳过，不参与判定。page/page_title/page_index 只做溯源（哪篇文章第几幅）。
CREATE TABLE IF NOT EXISTS shown_photos (
  id              TEXT PRIMARY KEY,
  user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  conversation_id TEXT NOT NULL DEFAULT '',
  message_id      TEXT,
  file            TEXT NOT NULL DEFAULT '',
  origin          TEXT NOT NULL DEFAULT '',
  sha1            TEXT NOT NULL DEFAULT '',
  ahash           TEXT NOT NULL DEFAULT '',
  dhash           TEXT NOT NULL DEFAULT '',
  caption         TEXT NOT NULL DEFAULT '',
  page            TEXT NOT NULL DEFAULT '',
  page_title      TEXT NOT NULL DEFAULT '',
  page_index      INTEGER NOT NULL DEFAULT 0,
  shown_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shown_user ON shown_photos(user_id, shown_at DESC);
CREATE INDEX IF NOT EXISTS idx_shown_file ON shown_photos(user_id, file);

CREATE TABLE IF NOT EXISTS profiles (
  user_id            TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  home_city          TEXT,
  home_place         TEXT,
  home_kind          TEXT,              -- 常住地址性质：home/school/work/other
  home_lat           REAL,              -- 常住地址在地图上的纬度（GCJ-02）
  home_lng           REAL,
  current_place      TEXT,              -- 最近一次「更新当前位置」的地址文本
  current_lat        REAL,
  current_lng        REAL,
  current_updated_at REAL,
  me_tip_dismissed   INTEGER NOT NULL DEFAULT 0,  -- 「我的」提醒气泡：本账号已不再显示
  wake_habit         TEXT,
  transport_pref     TEXT,
  budget_level       TEXT,
  companions         TEXT,
  diet               TEXT,
  updated_at         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
  id         TEXT PRIMARY KEY,
  user_id    TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  key        TEXT NOT NULL,
  value      TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT 'user',   -- user | inferred
  confidence REAL NOT NULL DEFAULT 1.0,
  created_at REAL NOT NULL,
  last_used  REAL
);
CREATE INDEX IF NOT EXISTS idx_mem_user ON memories(user_id, created_at DESC);
