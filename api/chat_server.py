import socketio
import uuid
import time
import asyncio
import json

# 改成
from redis.asyncio import Redis
from sqlalchemy.orm import Session
from sql.start import get_db
from sql.people_models import Message, ConversationSession, ChatRoom, NurseWorkShift
from sql.people_models import SenderType, SessionStatus, SessionType
from sql.nurse_curd import  unassign_patient_from_specific_nurse_by_phone
from typing import Optional, Dict, List
from datetime import datetime
from sql.chat_histoty_curd import get_room_uuid_by_id
from sql.chat_histoty_curd import update_message_session_uuid
import httpx
import urllib3
from sqlalchemy.exc import SQLAlchemyError, PendingRollbackError
from sql.ai_curd import delete_patient_current_session_and_clear,update_chat_room_current_session_uuid_by_patient
from sql.nurse_curd import update_nurses_last_login

import logging
# 配置日志（非常重要）
logger = logging.getLogger(__name__)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from sql.chat_histoty_curd import (
    get_or_create_patient_chat_room,
    get_nurse_patient_chat_room,
    get_chat_room_by_uuid,
    get_or_create_message,
    update_message_read_status
)

# =========================
# AI 全局配置 稳定版
# =========================
AI_BASE_URL = "https://agent.dialog.polyusn.com"
SESSION_TIMEOUT_HOURS = 4

# =========================
# 生产环境：Redis 连接 (AWS 可用)
# =========================
redis: Redis = None

REDIS_ONLINE_USER = "chat:online_user"
REDIS_USER_ROLE = "chat:user_role"
REDIS_SID_TO_USER = "chat:sid_to_user"
REDIS_ROOM_INFO = "chat:room_info"
REDIS_AI_REPLY_LOCK = "chat:ai_replying"

# =========================
# 会话控制状态（新增）
# =========================
REDIS_ROOM_CONTROL_PREFIX = "chat:room_control:"
REDIS_ROOM_NURSE_SIDS_PREFIX = "chat:room_nurse_sids:"

CONTROL_AI_ACTIVE = "AI_ACTIVE"
CONTROL_TAKEOVER_PENDING = "TAKEOVER_PENDING"
CONTROL_HUMAN_CONTROLLED = "HUMAN_CONTROLLED"

NURSE_LEASE_SECONDS = 90

LEASE_TASK_INTERVAL = 15  # 租约过期扫描间隔（秒）

def _control_key(room_uuid: str) -> str:
    return f"{REDIS_ROOM_CONTROL_PREFIX}{room_uuid}"


def _nurse_sids_key(room_uuid: str) -> str:
    return f"{REDIS_ROOM_NURSE_SIDS_PREFIX}{room_uuid}"

async def _write_hash(key: str, mapping: dict) -> None:
    """兼容旧版 redis-py：逐个 HSET，避免 mapping 关键字不生效导致 HSET 参数不足"""
    if not mapping:
        return
    for field, value in mapping.items():
        await redis.hset(key, field, value)

async def _ensure_room_control(room_uuid: str) -> None:
    """
    确保控制状态 key 存在。
    - 不存在：初始化为 AI_ACTIVE。
    - 已存在但是"半残状态"（非 AI_ACTIVE 但 owner 为空且 lease 为 0）：视为无效，重置为 AI_ACTIVE。
    不再从旧的 ai_enabled/abort_ai 推断。
    """
    key = _control_key(room_uuid)
    raw = await redis.hgetall(key)
    if not raw:
        await _write_hash(key, {
            "control_state": CONTROL_AI_ACTIVE,
            "owner_id": "",
            "lease_expires_at": 0,
            "version": 1,
            "generation": 1,
        })
        return

    state = raw.get("control_state", CONTROL_AI_ACTIVE)
    owner = raw.get("owner_id") or ""
    lease = int(raw.get("lease_expires_at") or 0)
    if state != CONTROL_AI_ACTIVE and not owner and lease == 0:
        # 无 owner、无租约的接管态是无效状态（旧代码从 ai_enabled 推断会留下这种）
        await _write_hash(key, {
            "control_state": CONTROL_AI_ACTIVE,
            "owner_id": "",
            "lease_expires_at": 0,
        })
        await redis.hincrby(key, "version", 1)
        logger.warning(f"_ensure_room_control 自愈无效控制状态 room={room_uuid} old_state={state}")

async def get_room_control(room_uuid: str) -> dict:
    raw = await redis.hgetall(_control_key(room_uuid))
    if not raw:
        return {
            "control_state": CONTROL_AI_ACTIVE,
            "owner_id": "",
            "lease_expires_at": 0,
            "version": 0,
            "generation": 0,
        }
    return {
        "control_state": raw.get("control_state", CONTROL_AI_ACTIVE),
        "owner_id": raw.get("owner_id") or "",
        "lease_expires_at": int(raw.get("lease_expires_at") or 0),
        "version": int(raw.get("version") or 0),
        "generation": int(raw.get("generation") or 0),
    }


async def set_room_control(room_uuid: str, bump_version: bool = True, **fields) -> int:
    """
        写控制状态。只有 control_state / owner_id / generation 变化时才 bump_version。
        纯续租（lease_expires_at）请传 bump_version=False，避免 version 被心跳刷高。

        返回当前 version（bump 后或未 bump 的当前值）。
        """
    key = _control_key(room_uuid)
    if not await redis.exists(key):
        await _write_hash(key, {
            "control_state": CONTROL_AI_ACTIVE,
            "owner_id": "",
            "lease_expires_at": 0,
            "version": 1,
            "generation": 1,
        })

    allowed = {"control_state", "owner_id", "lease_expires_at", "generation"}
    mapping = {k: ("" if v is None else v) for k, v in fields.items() if k in allowed}
    if mapping:
        await _write_hash(key, mapping)

    if bump_version:
        return await redis.hincrby(key, "version", 1)
    return int(await redis.hget(key, "version") or 0)

async def _atomic_set_control(
    room_uuid: str,
    expected_version: int,
    state: str,
    owner_id: str,
    lease_expires_at: int,
    bump_generation: bool = False,
) -> tuple[bool, int]:
    """
    CAS 更新控制状态：只有当前 version == expected_version 才更新。
    返回 (success, new_or_current_version)。
    用 WATCH + MULTI 实现，不依赖 Lua。
    """
    key = _control_key(room_uuid)
    try:
        async with redis.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            current = await pipe.hget(key, "version")
            if current is None:
                await pipe.unwatch()
                return False, 0
            if int(current) != int(expected_version):
                await pipe.unwatch()
                return False, int(current)

            pipe.multi()
            await pipe.hset(key, "control_state", state)
            await pipe.hset(key, "owner_id", owner_id or "")
            await pipe.hset(key, "lease_expires_at", str(lease_expires_at))
            if bump_generation:
                await pipe.hincrby(key, "generation", 1)
            await pipe.hincrby(key, "version", 1)
            await pipe.execute()
            return True, int(expected_version) + 1
    except Exception as e:
        logger.error(f"_atomic_set_control error room={room_uuid}: {e}", exc_info=True)
        return False, 0


async def _broadcast_room_state(room_uuid: str) -> None:
    """广播控制状态快照。前端目前不监听 conversation:state，先发出去不影响现有逻辑。"""
    ctrl = await get_room_control(room_uuid)
    room = await get_room(room_uuid)
    await sio.emit("conversation:state", {
        "room_uuid": room_uuid,
        "control_state": ctrl["control_state"],
        "owner_id": ctrl["owner_id"],
        "version": ctrl["version"],
        "lease_expires_at": ctrl["lease_expires_at"],
        "ai_session_id": room.get("ai_session_id") if room else None,
    }, room=room_uuid)


async def _add_nurse_sid(room_uuid: str, sid: str) -> int:
    return await redis.sadd(_nurse_sids_key(room_uuid), sid)


async def _remove_nurse_sid(room_uuid: str, sid: str) -> int:
    return await redis.srem(_nurse_sids_key(room_uuid), sid)


async def _count_nurse_sids(room_uuid: str) -> int:
    return await redis.scard(_nurse_sids_key(room_uuid))

# 用户登录时间记录相关 Redis Key
REDIS_LAST_SEEN = "user:last_seen"           # Hash: patient_id -> timestamp (秒)
REDIS_LAST_SEEN_NURSE   = "user:last_seen_nurse"
REDIS_LOGIN_FLAG = "user:login_flag"         # String 临时锁，用于去重
LOGIN_FLAG_EXPIRE = 60                       # 1分钟内不重复记录
SYNC_INTERVAL = 300                           # 每300秒同步一次到 MySQL

# 优化broadcast_online_status，减少对数据库的重复查询，通过 Redis 缓存护士-患者映射关系来提升性能
# 护士-患者映射关系缓存
REDIS_NURSE_PATIENTS_PREFIX = "nurse:patients:"   # 后接 nurse_id，存储 Set of patient_ids
REDIS_PATIENT_NURSE_PREFIX = "patient:nurse:"     # 后接 patient_id，存储对应的 nurse_id

async def init_redis_once():
    global redis
    if redis is not None:
        return
    redis = Redis.from_url(
        "redis://localhost:6379/0",
        encoding="utf-8",
        decode_responses=True
    )
    await redis.ping()
    print("✅ Redis 已连接（全局仅一次）")

    # ✅ 服务器启动 → 清空所有在线状态（确保重启后清空）
    await redis.delete(REDIS_ONLINE_USER)
    await redis.delete(REDIS_USER_ROLE)
    await redis.delete(REDIS_SID_TO_USER)

    # ✅ 重启后所有 socket 连接失效，清空护士房间 sid 集合，避免孤儿 sid
    async for key in redis.scan_iter(match=f"{REDIS_ROOM_NURSE_SIDS_PREFIX}*", count=500):
        await redis.delete(key)

    # ✅ room_info 里的 nurse_sid / nurse_id 也是旧连接留下的，一并清空
    # 注意：这里直接操作 Redis，不依赖 get_room / save_room（它们定义在后面）
    for room_uuid in await redis.hkeys(REDIS_ROOM_INFO):
        raw = await redis.hget(REDIS_ROOM_INFO, room_uuid)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        data["nurse_sid"] = None
        data["nurse_id"] = None
        await redis.hset(REDIS_ROOM_INFO, room_uuid, json.dumps(data))

    # 预热护士-患者缓存
    await warmup_nurse_patient_cache()

    asyncio.create_task(sync_last_seen_to_db())
    print("🔄 后台登录时间同步任务已启动")

    asyncio.create_task(lease_expiry_task())
    print("🔄 租约过期扫描任务已启动")

from sql.patient_curd import update_patients_last_login
async def sync_last_seen_to_db():
    while True:
        try:
            await asyncio.sleep(SYNC_INTERVAL)
            all_data = await redis.hgetall(REDIS_LAST_SEEN)
            if not all_data:
                continue

            updates = []
            for patient_id_str, timestamp_str in all_data.items():
                try:
                    patient_id = int(patient_id_str)
                    ts = int(timestamp_str)
                except ValueError:
                    continue
                updates.append((patient_id, ts))

            if not updates:
                continue

            db = next(get_db())
            try:
                update_patients_last_login(db, updates)
                logger.info(f"✅ 批量更新了 {len(updates)} 条患者登录时间")
            except Exception as e:
                db.rollback()
                logger.error(f"❌ 批量更新登录时间失败: {e}")
            finally:
                db.close()

            await redis.hdel(REDIS_LAST_SEEN, *[str(u[0]) for u in updates])

            # ---------- 处理护士 ----------
            nurse_data = await redis.hgetall(REDIS_LAST_SEEN_NURSE)
            if nurse_data:
                updates_n = []
                for nid_str, ts_str in nurse_data.items():
                    try:
                        nid = int(nid_str)
                        ts = int(ts_str)
                    except ValueError:
                        continue
                    updates_n.append((nid, ts))
                if updates_n:
                    db = next(get_db())
                    try:
                        update_nurses_last_login(db, updates_n)
                        logger.info(f"✅ 批量更新了 {len(updates_n)} 条护士登录时间")
                    except Exception as e:
                        db.rollback()
                        logger.error(f"❌ 批量更新护士登录时间失败: {e}")
                    finally:
                        db.close()
                    await redis.hdel(REDIS_LAST_SEEN_NURSE, *[str(u[0]) for u in updates_n])

        except Exception as e:
            logger.error(f"❌ 同步任务异常: {e}")
            await asyncio.sleep(5)

async def lease_expiry_task():
    """每 15 秒扫描一次，接管租约过期的房间自动释放为 AI_ACTIVE。"""
    while True:
        try:
            await asyncio.sleep(LEASE_TASK_INTERVAL)
            now = int(time.time())
            async for key in redis.scan_iter(match=f"{REDIS_ROOM_CONTROL_PREFIX}*", count=200):
                raw = await redis.hgetall(key)
                if not raw:
                    continue
                state = raw.get("control_state", CONTROL_AI_ACTIVE)
                if state == CONTROL_AI_ACTIVE:
                    continue
                lease = int(raw.get("lease_expires_at") or 0)
                if lease == 0 or lease > now:
                    continue

                room_uuid = key[len(REDIS_ROOM_CONTROL_PREFIX):]
                current_version = int(raw.get("version") or 0)
                success, _ = await _atomic_set_control(
                    room_uuid=room_uuid,
                    expected_version=current_version,
                    state=CONTROL_AI_ACTIVE,
                    owner_id="",
                    lease_expires_at=0,
                    bump_generation=True,
                )
                if not success:
                    # 扫描期间被心跳/接管改过，下一轮再处理
                    continue

                await _broadcast_room_state(room_uuid)
                logger.info(f"租约过期自动释放 room={room_uuid} version={current_version}->{current_version + 1}")
        except Exception as e:
            logger.error(f"lease_expiry_task error: {e}", exc_info=True)
            await asyncio.sleep(5)

# ==================== 护士-患者映射缓存辅助函数 ====================
async def cache_patient_nurse(patient_id: int, nurse_id: int):
    """缓存患者与护士的绑定关系"""
    await redis.sadd(f"{REDIS_NURSE_PATIENTS_PREFIX}{nurse_id}", str(patient_id))
    await redis.set(f"{REDIS_PATIENT_NURSE_PREFIX}{patient_id}", str(nurse_id))

async def remove_patient_nurse_cache(patient_id: int, nurse_id: int):
    """删除患者与护士的缓存关系（解除绑定时）"""
    await redis.srem(f"{REDIS_NURSE_PATIENTS_PREFIX}{nurse_id}", str(patient_id))
    await redis.delete(f"{REDIS_PATIENT_NURSE_PREFIX}{patient_id}")

async def get_patient_nurse_id_from_cache(patient_id: str) -> str | None:
    """从缓存获取患者的护士ID，如果没有则返回 None"""
    return await redis.get(f"{REDIS_PATIENT_NURSE_PREFIX}{patient_id}")

async def get_nurse_patient_ids_from_cache(nurse_id: str) -> List[str]:
    """从缓存获取护士所有患者的ID列表"""
    members = await redis.smembers(f"{REDIS_NURSE_PATIENTS_PREFIX}{nurse_id}")
    return list(members) if members else []

async def warmup_nurse_patient_cache():
    """从数据库加载所有护士-患者绑定关系，写入 Redis 缓存"""
    db = next(get_db())
    try:
        from sql.people_models import Patient
        patients = db.query(Patient).filter(Patient.assigned_nurse_id.isnot(None)).all()
        for p in patients:
            if p.assigned_nurse_id:
                await cache_patient_nurse(p.patient_id, p.assigned_nurse_id)
        logger.info(f"✅ 已预热 {len(patients)} 条护士-患者绑定关系")
    except Exception as e:
        logger.error(f"❌ 预热护士-患者缓存失败: {e}")
    finally:
        db.close()

# =========================
# Socket.IO 服务
# =========================
allowed_origins = [
    "http://localhost:5173",
    "https://dialog.polyusn.com",
    "http://ec2-18-141-14-49.ap-southeast-1.compute.amazonaws.com:8081"
]

sio = socketio.AsyncServer(
    cors_allowed_origins=allowed_origins,
    async_mode="asgi",
    cors_credentials=True,
    allow_headers=["*"],
    max_http_buffer_size=1e8,
)

# =========================
# AI 工具方法
# =========================
async def ai_public_chat(message: str, session_id: str = None, room_uuid: str = None):
    payload = {"message": message.strip()}
    if session_id:
        payload["session_id"] = session_id

    try:
        async with httpx.AsyncClient(verify=False, timeout=250.0) as client:
            res = await client.post(f"{AI_BASE_URL}/api/public/chat", json=payload)
        return res.status_code, res.json()
    except Exception as e:
        logger.error(f"AI 请求失败: {str(e)}")
        return -1, {}

# =========================
# 房间操作（Redis 稳定版）
# =========================
async def get_room(room_uuid: str) -> dict:
    data = await redis.hget(REDIS_ROOM_INFO, room_uuid)
    return json.loads(data) if data else {}

async def save_room(room_uuid: str, data: dict):
    await redis.hset(REDIS_ROOM_INFO, room_uuid, json.dumps(data))

async def del_room(room_uuid: str):
    await redis.hdel(REDIS_ROOM_INFO, room_uuid)

# =========================
# 辅助函数
# =========================
def get_current_active_session(room_id: str, db: Session) -> Optional[ConversationSession]:
    return db.query(ConversationSession).filter(
        ConversationSession.room_id == int(room_id),
        ConversationSession.session_status == SessionStatus.ACTIVE
    ).order_by(ConversationSession.start_time.desc()).first()

async def create_new_session(room_id: str, user_id: str, role: str, db: Session, ai_session_id: str = None) -> ConversationSession:
    room = db.query(ChatRoom).filter(ChatRoom.room_id == int(room_id)).first()
    session_count = db.query(ConversationSession).filter(
        ConversationSession.room_id == int(room_id)
    ).count()
    session_number = session_count + 1

    nurse_shift_id = None
    session_type = SessionType.AI_ONLY

    if room and room.nurse_id and room.current_shift_id:
        shift = db.query(NurseWorkShift).filter(
            NurseWorkShift.shift_id == room.current_shift_id
        ).first()
        if shift and shift.is_working_hours:
            nurse_shift_id = shift.shift_id
            session_type = SessionType.NURSE_ASSISTED

    new_session = ConversationSession(
        room_id=int(room_id),
        session_uuid=ai_session_id,
        session_number=session_number,
        session_type=session_type,
        session_status=SessionStatus.ACTIVE,
        start_time=datetime.now(),
        nurse_shift_id=nurse_shift_id
    )
    db.add(new_session)
    db.commit()
    db.refresh(new_session)
    return new_session

def role_to_sender_type(role: str) -> str:
    if role == "patient":
        return "patient"
    elif role == "nurse":
        return "nurse"
    elif role == "ai":
        return "ai"
    elif role == "system":
        return "system"
    else:
        return "system"

# =========================
# 安全异步任务（不崩溃）
# =========================
async def safe_task(coro):
    try:
        await coro
    except Exception as e:
        print(f"[任务异常] {e}")

# =========================
# 连接
# =========================
@sio.event
async def connect(sid, environ, auth):
    if not auth:
        return


    await init_redis_once()
    user_id = str(auth.get("user_id"))
    role = auth.get("role")
    if not user_id or not role or role not in ["nurse", "patient"]:
        return

    await redis.hset(REDIS_ONLINE_USER, user_id, sid)
    await redis.hset(REDIS_USER_ROLE, user_id, role)
    await redis.hset(REDIS_SID_TO_USER, sid, user_id)
    print(f"{role} {user_id} 上线")

    # 记录最后登录时间（患者和护士共用去重锁，但 key 带上角色）
    flag_key = f"login_flag:{role}:{user_id}"
    if not await redis.exists(flag_key):
        await redis.setex(flag_key, LOGIN_FLAG_EXPIRE, "1")
        current_ts = int(time.time())
        if role == "patient":
            await redis.hset(REDIS_LAST_SEEN, user_id, current_ts)   # 仍用原来的 REDIS_LAST_SEEN
        elif role == "nurse":
            await redis.hset(REDIS_LAST_SEEN_NURSE, user_id, current_ts)

    if role == "patient":
        await get_nurse_online_status(sid, auth)
    elif role == "nurse":
        await get_patients_online_status(sid, auth)
    try:
        db: Session = next(get_db())

        await broadcast_online_status(user_id, role, online=True)
    finally:
        db.close()

@sio.event
async def disconnect(sid):
    user_id = await redis.hget(REDIS_SID_TO_USER, sid)
    if not user_id:
        return

    role = await redis.hget(REDIS_USER_ROLE, user_id)
    await redis.hdel(REDIS_ONLINE_USER, user_id)
    await redis.hdel(REDIS_USER_ROLE, user_id)
    await redis.hdel(REDIS_SID_TO_USER, sid)

    try:
        async for key in redis.scan_iter(match=f"{REDIS_ROOM_NURSE_SIDS_PREFIX}*", count=200):
            if not await redis.sismember(key, sid):
                continue
            room_uuid = key[len(REDIS_ROOM_NURSE_SIDS_PREFIX):]
            try:
                await _remove_nurse_sid(room_uuid, sid)

                room = await get_room(room_uuid)
                if room:
                    remaining = await _count_nurse_sids(room_uuid)
                    if remaining == 0:
                        room["nurse_sid"] = None
                        room["nurse_id"] = None
                        now = int(time.time())
                        # 只续租，不改控制状态 → bump_version=False
                        await set_room_control(
                            room_uuid,
                            bump_version=False,
                            lease_expires_at=now + NURSE_LEASE_SECONDS,
                        )
                        await save_room(room_uuid, room)

                await _broadcast_room_state(room_uuid)
            except Exception as e:
                logger.error(f"disconnect 清理房间失败 room={room_uuid} sid={sid}: {e}", exc_info=True)
    except Exception as e:
        logger.error(f"disconnect 扫描护士房间失败 sid={sid}: {e}", exc_info=True)

    print(f"{role} {user_id} 下线")

    db: Session = next(get_db())
    try:
        await broadcast_online_status(user_id, role, online=False)
    finally:
        db.close()

# =========================
# 加入房间
# =========================
@sio.event
async def join_room(sid, data):
    user_id = data["user_id"]
    role = data["role"]
    target_patient_id = data.get("target_patient_id")
    db: Session = next(get_db())

    try:
        if role == "patient":
            patient_id = int(user_id)
            chat_room, _ = get_or_create_patient_chat_room(db, patient_id)
            room_uuid = chat_room.room_uuid

            room = await get_room(room_uuid)
            if not room:
                room = {
                    "patient_sid": sid, "patient_id": patient_id,
                    "nurse_sid": None, "nurse_id": None,
                    "ai_session_id": None
                }
            else:
                room["patient_sid"] = sid
                room["patient_id"] = patient_id

            await save_room(room_uuid, room)
            await _ensure_room_control(room_uuid)

        elif role == "nurse":
            if not target_patient_id:
                raise Exception("护士必须指定病人ID")
            nurse_id = int(user_id)
            patient_id = int(target_patient_id)
            chat_room = get_nurse_patient_chat_room(db, nurse_id, patient_id, verify_assignment=True)
            room_uuid = chat_room.room_uuid

            room = await get_room(room_uuid)
            if not room:
                room = {
                    "patient_sid": None, "patient_id": patient_id,
                    "nurse_sid": sid, "nurse_id": nurse_id,
                    "ai_session_id": None
                }
            # 多护士连接：所有 sid 进 Set；nurse_sid / nurse_id 仅兼容旧代码保留
            await _add_nurse_sid(room_uuid, sid)
            if not room.get("nurse_sid"):
                room["nurse_sid"] = sid
            room["nurse_id"] = nurse_id
            await save_room(room_uuid, room)
            await _ensure_room_control(room_uuid)

        ctrl = await get_room_control(room_uuid)
        await sio.enter_room(sid, room_uuid)
        await sio.emit("room_joined", {
            "room_uuid": room_uuid,
            "role": role,
            "user_id": user_id,
            "success": True,
            # 新增：控制状态快照
            "control_state": ctrl["control_state"],
            "owner_id": ctrl["owner_id"],
            "version": ctrl["version"],
            "lease_expires_at": ctrl["lease_expires_at"],
        }, room=room_uuid)

        # 新增：广播一次状态，病人端暂时忽略
        await _broadcast_room_state(room_uuid)

    except Exception as e:
        await sio.emit("join_error", {"error": str(e)}, to=sid)
    finally:
        db.close()

@sio.event
async def get_patients_online_status(sid, data):
    nurse_id = data.get("user_id")
    if not nurse_id:
        return

    patient_ids = await get_nurse_patient_ids_from_cache(nurse_id)
    online_list = []
    for pid in patient_ids:
        is_online = await redis.hexists(REDIS_ONLINE_USER, pid)
        online_list.append({"user_id": pid, "online": is_online})
    await sio.emit("patients_online", online_list, to=sid)

@sio.event
async def get_nurse_online_status(sid, data):
    patient_id = data.get("user_id")
    if not patient_id:
        return

    nurse_id = await get_patient_nurse_id_from_cache(patient_id)
    if not nurse_id:
        await sio.emit("nurse_online", {"nurse_online": False}, to=sid)
        return
    is_online = await redis.hexists(REDIS_ONLINE_USER, nurse_id)
    await sio.emit("nurse_online", {"nurse_online": is_online}, to=sid)

# =========================
# 发送消息 & AI 回复
# =========================
@sio.event
async def send_message(sid, data):
    room_uuid = data.get("room_uuid")
    role = data["role"]
    if not room_uuid:
        return

    # 每次都拿全新的 DB 会话，不要复用
    db: Session = next(get_db())

    try:

        chat_room = get_chat_room_by_uuid(db, room_uuid)
        if not chat_room:
            return

        sender_id = int(data["user_id"])
        active_session = get_current_active_session(str(chat_room.room_id), db)
        room = await get_room(room_uuid)
        current_ai_session_id = room.get("ai_session_id")

        message, _ = get_or_create_message(
            db=db,
            session_uuid=str(active_session.session_uuid) if active_session else None,
            sender_type=role_to_sender_type(role),
            sender_id=sender_id,
            content=data["content"],
            message_uuid=data.get("message_uuid",None),
            chat_mode=data.get("chatMode", "AI"),
            temp_id=data.get("temp_id"),
            room_id=chat_room.room_id,
            chat_room=chat_room,
        )

        # chat_room.last_activity_time = datetime.now()
        # db.commit()

        msg = {
            "message_uuid": message.message_uuid,
            "room_uuid": room_uuid,
            "user_id": data["user_id"],
            "role": role,
            "content": data["content"],
            "timestamp": int(time.time() * 1000),
            "streaming": False,
            "chatMode": data.get("chatMode", "AI"),
            "temp_id": data.get("temp_id"),
            "from_name": data.get("from_name")
        }
        await sio.emit("receive_message", msg, room=room_uuid)

        # AI 是否回复只读服务端控制状态，不再看客户端 chatMode
        if role == "patient":
            await _ensure_room_control(room_uuid)
            ctrl = await get_room_control(room_uuid)
            if ctrl["control_state"] == CONTROL_AI_ACTIVE:
                ai_message_uuid = data.get("ai_message_uuid", None)
                task = asyncio.create_task(safe_task(
                    handle_ai_reply(
                        room_uuid,
                        msg,
                        current_ai_session_id,
                        message_uuid=message.message_uuid,
                        ai_message_uuid=ai_message_uuid,
                        generation=ctrl["generation"],
                    )
                ))

    # 🔥 关键 1：专门捕获 SQLAlchemy 事务错误
    except PendingRollbackError as e:
        print(f"\n=====================================")
        print(f"❌ PendingRollbackError 事务失效")
        print(f"📜 错误信息：{str(e)}")
        print(f"🔴 异常类型：{type(e).__name__}")
        print(f"🚽 房间 UUID：{room_uuid}")
        print(f"=====================================\n")

        msg = {
            "message_uuid": (uuid.uuid4()),
            "room_uuid": room_uuid,
            "user_id": data["user_id"],
            "role": role,
            "content": "抱歉，當前出了點網絡問題，請刷新頁面稍後重試",
            "timestamp": int(time.time() * 1000),
            "streaming": False,
            "chatMode": data.get("chatMode", "AI"),
            "temp_id": data.get("temp_id"),
            "from_name": data.get("from_name")
        }
        await sio.emit("receive_message", msg, room=room_uuid)

        db.rollback()
        logger.error("PendingRollbackError occurred, rolled back.")
        print("🔥 已修复失效事务：强制回滚并重置连接")

        # ========== 新增：错误消息入库 ==========
        get_or_create_message(
            db=db,
            session_uuid=str(active_session.session_uuid) if active_session else None,
            sender_type=role_to_sender_type("system"),
            sender_id=-1,
            content="抱歉，當前出了點網絡問題，請刷新頁面稍後重試",
            message_uuid=str(uuid.uuid4()),
            chat_mode=data.get("chatMode", "AI"),
            temp_id=data.get("temp_id"),
            room_id=chat_room.room_id,
            chat_room=chat_room,
        )

    # 🔥 关键 2：捕获所有数据库错误
    except SQLAlchemyError as e:
        db.rollback()
        logger.error(f"Database error: {e}")

    # 其他异常
    except Exception as e:
        db.rollback()
        logger.error(f"Unknown error: {e}")

    # 🔥 关键 3：无论如何都彻底清理会话
    finally:
        db.close()

async def _emit_ai_error(room_uuid: str, ai_message_uuid: Optional[str], content: str, is_timeout: bool = False):
    """统一的 AI 错误/超时消息推送（不入库，避免污染聊天记录）"""
    if not ai_message_uuid:
        logger.warning(f"_emit_ai_error 无 ai_message_uuid，跳过 room={room_uuid} content={content}")
        return
    try:
        await sio.emit("receive_message", {
            "message_uuid": ai_message_uuid,
            "room_uuid": room_uuid,
            "user_id": "ai",
            "role": "ai",
            "content": content,
            "streaming": False,
            "chatMode": "AI",
            "is_timeout": is_timeout,
        }, room=room_uuid)
    except Exception as e:
        logger.error(f"_emit_ai_error 推送失败 room={room_uuid}: {e}")

async def handle_ai_reply(room_uuid, user_msg, ai_session_id, message_uuid=None, ai_message_uuid=None, generation=None):
    # ==================== 第一阶段：获取必要信息（短暂持有 DB 连接） ====================
    lock_key = f"{REDIS_AI_REPLY_LOCK}:{room_uuid}"
    await redis.set(lock_key, "1", ex=400)  # 锁时间延长到200秒，避免并发冲突

    # 1. 从 Redis 获取房间信息（不需要 DB）
    room = await get_room(room_uuid)
    if not room:
        await redis.delete(lock_key)
        return

    # 前置校验：任务启动时如果已经不是 AI_ACTIVE，直接丢弃
    ctrl_now = await get_room_control(room_uuid)
    if ctrl_now["control_state"] == CONTROL_HUMAN_CONTROLLED:
        await redis.delete(lock_key)
        logger.info(f"AI 任务启动前已被接管，丢弃 room={room_uuid}")
        return

    patient_id = room.get("patient_id")
    if not patient_id:
        await redis.delete(lock_key)
        await _emit_ai_error(room_uuid, ai_message_uuid, "會話信息異常，請刷新頁面後重試")
        return

    # 2. 从数据库快速获取 chat_room 信息，然后立即释放连接
    db_quick: Session = next(get_db())
    try:
        chat_room = get_chat_room_by_uuid(db_quick, room_uuid)
        if not chat_room:
            await redis.delete(lock_key)
            await _emit_ai_error(room_uuid, ai_message_uuid, "聊天室異常，請刷新頁面後重試")
            return
        room_id = chat_room.room_id
        # 还可以在这里获取其他必要的数据库信息（如 nurse_id 等），但不要过多
    finally:
        db_quick.close()  # ⚠️ 立即归还连接，之后不再持有

    # ==================== 第二阶段：发起 AI 请求（不持有任何 DB 连接） ====================
    # ==================== 第一次调用（180 秒超时） ====================
    try:
        status, ai_data = await asyncio.wait_for(
            ai_public_chat(
                message=user_msg["content"],
                session_id="",
                room_uuid=room_uuid
            ),
            timeout=180.0
        )
        first_timed_out = False
    except asyncio.TimeoutError:
        status, ai_data = -1, {}
        first_timed_out = True
        logger.error(f"AI 第一次请求超时 180 秒 room={room_uuid}")

    if status == 200:
        logger.info(f"AI正常回复ID为{patient_id}的问题")

    if status != 200:
        timeout_msg = "AI 响应超时，请点击重试" if first_timed_out else "AI 服务出现异常，抱歉，请稍后重试"
        await _emit_ai_error(room_uuid, ai_message_uuid, timeout_msg, is_timeout=True)
        await redis.delete(lock_key)
        # 入库（保留原有入库逻辑）
        db_quick: Session = next(get_db())
        get_or_create_message(
            db=db_quick,
            session_uuid="",
            sender_type="ai",
            sender_id=0,
            content=timeout_msg,
            message_uuid=ai_message_uuid,
            chat_mode="AI",
            temp_id=None,
            room_id=room_id,
        )
        try:
            db_quick.commit()
        except Exception as err:
            db_quick.rollback()
            logger.error(f"错误消息入库提交失败: {err}")
        finally:
            db_quick.close()
        return

    ai_state = ai_data.get("state", "").strip()
    ai_text = ai_data.get("message", "").strip()
    new_session_id = ai_data.get("session_id")
    reply_text = ""

    # ==================== stopped 重试（仅在第一次未超时时允许，60 秒超时） ====================
    if ai_state == "stopped" and not first_timed_out:
        try:
            status2, ai_data2 = await asyncio.wait_for(
                ai_public_chat(
                    message=user_msg["content"],
                    session_id="",
                    room_uuid=room_uuid
                ),
                timeout=60.0
            )
        except asyncio.TimeoutError:
            status2, ai_data2 = -1, {}
            logger.error(f"AI 重试超时 60 秒 room={room_uuid}")

        if status2 != 200:
            retry_msg = "AI 重試超時，請重試"
            await _emit_ai_error(room_uuid, ai_message_uuid, retry_msg, is_timeout=True)
            await redis.delete(lock_key)
            # 入库（保留原有逻辑）
            db_quick: Session = next(get_db())
            get_or_create_message(
                db=db_quick,
                session_uuid="",
                sender_type="ai",
                sender_id=0,
                content=retry_msg,
                message_uuid=ai_message_uuid,
                chat_mode="AI",
                temp_id=None,
                room_id=room_id,
            )
            try:
                db_quick.commit()
            except Exception as err:
                db_quick.rollback()
                logger.error(f"错误消息入库提交失败: {err}")
            finally:
                db_quick.close()
            return

        new_session_id = ai_data2.get("session_id")
        reply_text = ai_data2.get("message", "").strip()
        need_clear_and_recreate = True
        ai_data = ai_data2
    else:
        need_clear_and_recreate = False

    # 处理其他状态
    if ai_state == "needs_input":
        reply_text = ai_text if ai_text else "請您補充相關資料，我才能繼續為您評估。"
    elif ai_state == "urgent":
        reply_text = ai_text if ai_text else "偵測到健康風險，建議您盡快諮詢醫護人員。您可以直接輸入'轉人工'，或者點擊下方緊急聯係護士按鈕。"
    elif ai_state == "in_progress":
        reply_text = ai_text if ai_text else "處理中，請稍後..."
    elif ai_state == "completed":
        reply_text = ai_text if ai_text else "本次諮詢已完成。"

    # 更新 Redis 中的 session_id
    if room.get("ai_session_id") != new_session_id and new_session_id:
        room["ai_session_id"] = new_session_id
        await save_room(room_uuid, room)

    # ==================== 第三阶段：AI 返回后，重新获取 DB 连接进行写库 ====================
    db: Session = next(get_db())
    try:
        # 如果是 stopped 状态，需要先清除旧的 session 并创建新的
        if need_clear_and_recreate:
            # 清除当前患者的 session
            is_ok = delete_patient_current_session_and_clear(db=db, patient_id=int(patient_id))
            if not is_ok:
                # 清除失败，发送错误消息并返回
                ai_msg = {
                    "message_uuid": ai_message_uuid,
                    "room_uuid": room_uuid,
                    "user_id": "ai",
                    "role": "ai",
                    "content": "AI 服務出現異常，抱歉，請稍後重試",
                    "streaming": False,
                    "chatMode": "AI",
                    "state": "stopped"
                }
                await sio.emit("receive_message", ai_msg, room=room_uuid)
                await redis.delete(lock_key)
                return  # 注意：这里 return 后 finally 会执行

            # 创建新 session
            active_session = await create_new_session(
                room_id=str(room_id),
                user_id=str(patient_id),
                role="patient",
                db=db,
                ai_session_id=new_session_id
            )
            # 更新 chat_room 的当前 session_uuid
            update_chat_room_current_session_uuid_by_patient(db, patient_id, new_session_id)
            # 更新用户消息的 session_uuid
            if message_uuid:
                update_message_session_uuid(db, message_uuid, new_session_id)
        else:
            # 非 stopped 状态，获取当前活跃 session
            active_session = get_current_active_session(str(room_id), db)
            if not active_session:
                # 如果没有活跃 session，则创建新的（与上面类似）
                active_session = await create_new_session(
                    room_id=str(room_id),
                    user_id=str(patient_id),
                    role="patient",
                    db=db,
                    ai_session_id=new_session_id
                )
                update_chat_room_current_session_uuid_by_patient(db, patient_id, new_session_id)
                if message_uuid:
                    update_message_session_uuid(db, message_uuid, new_session_id)

        # 保存 AI 回复消息到数据库
        if ai_message_uuid is None:
            ai_message_uuid = str(uuid.uuid4())
        get_or_create_message(
            db=db,
            session_uuid=str(active_session.session_uuid),
            sender_type="ai",
            sender_id=0,
            content=reply_text,
            message_uuid=ai_message_uuid,
            chat_mode="AI",
            temp_id=None,
            room_id=room_id,
        )

        # 提交事务
        db.commit()

    except Exception as e:
        db.rollback()
        logger.error(f"数据库操作失败: {e}", exc_info=True)
        # 发送错误消息给前端
        ai_msg = {
            "message_uuid": ai_message_uuid,
            "room_uuid": room_uuid,
            "user_id": "ai",
            "role": "ai",
            "content": "系統錯誤，請稍後重試",
            "streaming": False,
            "chatMode": "AI",
            "state": "stopped"
        }
        await sio.emit("receive_message", ai_msg, room=room_uuid)
        # 新增入库
        get_or_create_message(
            db=db,
            session_uuid="",
            sender_type="ai",
            sender_id=0,
            content="系統錯誤，請稍後重試",
            message_uuid=ai_message_uuid,
            chat_mode="AI",
            temp_id=None,
            room_id=room_id,
        )
        try:
            db.commit()
        except Exception as err:
            db.rollback()
            logger.error(f"错误消息入库提交失败: {err}")
            await redis.delete(lock_key)
        return  # 注意：return 后 finally 会执行

    finally:
        db.close()

    # ==================== 完成校验：generation / control_state ====================
    ctrl_done = await get_room_control(room_uuid)
    if generation is not None and ctrl_done["generation"] != generation:
        await redis.delete(lock_key)
        logger.info(f"AI 回复丢弃：generation 已变 room={room_uuid} task={generation} current={ctrl_done['generation']}")
        return

    if ctrl_done["control_state"] == CONTROL_HUMAN_CONTROLLED:
        await redis.delete(lock_key)
        logger.info(f"AI 回复丢弃：护士已接管 room={room_uuid}")
        return

    # 注意：这里不再提前计算 is_pending，流式发送结束后重新读状态

    # ==================== 第四阶段：推送给前端（流式发送） ====================
    base_msg = {
        "message_uuid": ai_message_uuid,
        "room_uuid": room_uuid,
        "user_id": "ai",
        "role": "ai",
        "chatMode": "AI",
        "isLoading": False,
    }

    if not reply_text:
        ai_msg = {**base_msg, "content": "", "streaming": False, "state": ai_state}
        await sio.emit("receive_message", ai_msg, room=room_uuid)
        await redis.delete(lock_key)
        return

    # 流式发送
    stream_delay = 0.08
    content_length = len(reply_text)
    chunk_size = 1
    for i in range(0, content_length, chunk_size):
        chunk = reply_text[i:i + chunk_size]
        stream_msg = {
            **base_msg,
            "content": chunk,
            "streaming": True,
            "state": ai_state
        }
        await sio.emit("receive_message", stream_msg, room=room_uuid)
        await asyncio.sleep(stream_delay)

    # 结束包
    end_msg = {
        **base_msg,
        "content": reply_text,
        "streaming": False,
        "state": ai_state
    }
    await sio.emit("receive_message", end_msg, room=room_uuid)

    # 流式发送结束后重新读状态，处理流式期间护士接管的情况
    ctrl_final = await get_room_control(room_uuid)
    if ctrl_final["control_state"] == CONTROL_TAKEOVER_PENDING:
        success, _ = await _atomic_set_control(
            room_uuid=room_uuid,
            expected_version=ctrl_final["version"],
            state=CONTROL_HUMAN_CONTROLLED,
            owner_id=ctrl_final["owner_id"],
            lease_expires_at=int(time.time()) + NURSE_LEASE_SECONDS,
            bump_generation=False,
        )
        if success:
            await _broadcast_room_state(room_uuid)
            logger.info(f"TAKEOVER_PENDING 转 HUMAN_CONTROLLED room={room_uuid}")
        else:
            logger.info(f"TAKEOVER_PENDING 转 HUMAN_CONTROLLED CAS 失败 room={room_uuid}")

    await redis.delete(lock_key)

# =========================
# 其他事件（已稳定化）
# =========================

@sio.event
async def takeover_request(sid, data):
    room_uuid = data.get("room_uuid")
    expected_version = data.get("expected_version")
    if not room_uuid or expected_version is None:
        await sio.emit("takeover:rejected", {"room_uuid": room_uuid, "reason": "bad_request"}, to=sid)
        return

    nurse_id = await redis.hget(REDIS_SID_TO_USER, sid)
    if not nurse_id:
        await sio.emit("takeover:rejected", {"room_uuid": room_uuid, "reason": "unauthenticated"}, to=sid)
        return

    room = await get_room(room_uuid)
    if not room:
        await sio.emit("takeover:rejected", {"room_uuid": room_uuid, "reason": "room_not_found"}, to=sid)
        return
    await _ensure_room_control(room_uuid)

    ctrl = await get_room_control(room_uuid)
    # 已被其他护士接管：拒绝
    if ctrl["control_state"] in (CONTROL_HUMAN_CONTROLLED, CONTROL_TAKEOVER_PENDING) and ctrl["owner_id"] not in ("", str(nurse_id)):
        await sio.emit("takeover:rejected", {
            "room_uuid": room_uuid,
            "reason": "already_taken",
            "current_version": ctrl["version"],
            "owner_id": ctrl["owner_id"],
        }, to=sid)
        return

    now = int(time.time())
    # 有正在生成的 AI 回复 → TAKEOVER_PENDING（当前这条允许完成）
    has_ai_pending = await redis.exists(f"{REDIS_AI_REPLY_LOCK}:{room_uuid}")
    target_state = CONTROL_TAKEOVER_PENDING if has_ai_pending else CONTROL_HUMAN_CONTROLLED

    success, new_version = await _atomic_set_control(
        room_uuid=room_uuid,
        expected_version=expected_version,
        state=target_state,
        owner_id=str(nurse_id),
        lease_expires_at=now + NURSE_LEASE_SECONDS,
        bump_generation=False,
    )
    if not success:
        await sio.emit("takeover:rejected", {
            "room_uuid": room_uuid,
            "reason": "version_conflict",
            "current_version": new_version,
        }, to=sid)
        return

    await _broadcast_room_state(room_uuid)
    await sio.emit("takeover:accepted", {
        "room_uuid": room_uuid,
        "control_state": target_state,
        "version": new_version,
        "owner_id": str(nurse_id),
    }, room=room_uuid)


@sio.event
async def takeover_release(sid, data):
    room_uuid = data.get("room_uuid")
    expected_version = data.get("expected_version")
    if not room_uuid or expected_version is None:
        await sio.emit("takeover:rejected", {"room_uuid": room_uuid, "reason": "bad_request"}, to=sid)
        return

    nurse_id = await redis.hget(REDIS_SID_TO_USER, sid)
    if not nurse_id:
        await sio.emit("takeover:rejected", {"room_uuid": room_uuid, "reason": "unauthenticated"}, to=sid)
        return

    ctrl = await get_room_control(room_uuid)
    if ctrl["owner_id"] and ctrl["owner_id"] != str(nurse_id):
        await sio.emit("takeover:rejected", {
            "room_uuid": room_uuid,
            "reason": "not_owner",
            "current_version": ctrl["version"],
        }, to=sid)
        return

    success, new_version = await _atomic_set_control(
        room_uuid=room_uuid,
        expected_version=expected_version,
        state=CONTROL_AI_ACTIVE,
        owner_id="",
        lease_expires_at=0,
        bump_generation=True,
    )
    if not success:
        await sio.emit("takeover:rejected", {
            "room_uuid": room_uuid,
            "reason": "version_conflict",
            "current_version": new_version,
        }, to=sid)
        return

    await _broadcast_room_state(room_uuid)

@sio.event
async def nurse_heartbeat(sid, data):
    room_uuids = data.get("room_uuids") or []
    nurse_id = await redis.hget(REDIS_SID_TO_USER, sid)
    if not nurse_id:
        return
    now = int(time.time())
    for room_uuid in room_uuids:
        ctrl = await get_room_control(room_uuid)
        # 只续自己拥有的、非 AI_ACTIVE 的接管租约
        if ctrl["owner_id"] == str(nurse_id) and ctrl["control_state"] != CONTROL_AI_ACTIVE:
            await set_room_control(
                room_uuid,
                bump_version=False,
                lease_expires_at=now + NURSE_LEASE_SECONDS,
            )

@sio.event
async def mark_message_read(sid, data):
    db: Session = next(get_db())
    try:
        update_message_read_status(db, data["message_uuid"], int(data["reader_id"]), data["reader_role"])
    finally:
        db.close()

async def broadcast_online_status(user_id: str, role: str, online: bool):
    data = {"user_id": user_id, "role": role, "online": online}
    if role == "patient":
        nid = await get_patient_nurse_id_from_cache(user_id)
        if nid and await redis.hexists(REDIS_ONLINE_USER, nid):
            await sio.emit("user_online_status", data, to=await redis.hget(REDIS_ONLINE_USER, nid))
    else:  # nurse
        pids = await get_nurse_patient_ids_from_cache(user_id)
        for pid in pids:
            if await redis.hexists(REDIS_ONLINE_USER, pid):
                await sio.emit("user_online_status", data, to=await redis.hget(REDIS_ONLINE_USER, pid))

# 只有護士才會離開房間，病人除了斷開鏈接，否則一直會在房間内
@sio.event
async def leave_room(sid, data):
    room_uuid = data.get("room_uuid")
    if not room_uuid:
        return

    # 1. 从护士 Set 移除当前 sid
    await _remove_nurse_sid(room_uuid, sid)

    # 2. 清理房间信息
    room = await get_room(room_uuid)
    if room:
        remaining = await _count_nurse_sids(room_uuid)
        if remaining == 0:
            # 所有护士连接都离开：清 nurse_sid/nurse_id，设置租约保留接管状态
            # 只续租，不改控制状态 → bump_version=False
            room["nurse_sid"] = None
            room["nurse_id"] = None
            now = int(time.time())
            await set_room_control(
                room_uuid,
                bump_version=False,
                lease_expires_at=now + NURSE_LEASE_SECONDS,
            )
            await save_room(room_uuid, room)
        # 还有连接则保留 nurse_sid/nurse_id 不动（旧字段，后续删除）

    # 3. 离开房间组
    await sio.leave_room(sid, room_uuid)

    # 4. 广播状态给房间剩余成员
    await _broadcast_room_state(room_uuid)

    # 5. 单独给离开的护士 sid 发一次快照（它已不在 room 内，用于护士端自己重置 chatMode）
    ctrl = await get_room_control(room_uuid)
    await sio.emit("conversation:state", {
        "room_uuid": room_uuid,
        "control_state": ctrl["control_state"],
        "owner_id": ctrl["owner_id"],
        "version": ctrl["version"],
        "lease_expires_at": ctrl["lease_expires_at"],
        "ai_session_id": room.get("ai_session_id") if room else None,
    }, to=sid)

    # 6. 旧事件保留，兼容现有前端提示
    await sio.emit("nurse_leave", room=room_uuid)

@sio.event
async def nurse_work_time_update(sid, data):
    nurse_id = data.get("nurse_id")
    if nurse_id:
        pids = await get_nurse_patient_ids_from_cache(str(nurse_id))
        for pid in pids:
            if await redis.hexists(REDIS_ONLINE_USER, pid):
                await sio.emit("nurse_work_time_changed", data, to=await redis.hget(REDIS_ONLINE_USER, pid))

# 護士分配病人事件,這是一對一通知的，不是對護士名下的所有人通知
@sio.event
async def add_new_patients(sid,data):
    nurse_id = data.get("nurse_id")
    send_data={"nurse_id": nurse_id,"is_add":True}
    for patient_id in data["patient_ids"]: #病人的id,是個數組，因爲可能會添加多個病人
        if await redis.hexists(REDIS_ONLINE_USER,patient_id ):
            # 如果對應的分配病人在綫則通知否則就不通知已經被分配了
            await sio.emit("patient_add",send_data,to=await redis.hget(REDIS_ONLINE_USER,patient_id))

@sio.event
async def remove_patient(sid,data):
    nurse_phone = data.get("nurse_phone")
    patient_phone = data.get("patient_phone")
    patient_id = data.get("patient_id")
    if nurse_phone and patient_phone:

        db = next(get_db())
        try:
            # 这里只是做双保险，如果在对应的网络接口没有成功删除，这里还会再次否则就只会通知
            patient, old_nurse_id = unassign_patient_from_specific_nurse_by_phone(
                db, patient_phone, nurse_phone
            )
            if patient and old_nurse_id:
                # 删除 Redis 缓存
                await remove_patient_nurse_cache(patient.patient_id, old_nurse_id)
                # 通知前端
                if await redis.hexists(REDIS_ONLINE_USER, str(patient.patient_id)):
                    await sio.emit("patient_remove", {"is_remove": True},
                                   to=await redis.hget(REDIS_ONLINE_USER, str(patient.patient_id)))
            elif patient is None:
                # 如果patient为空就说明在网络接口中已经成功移除分配了，现在就直接通知就行了
                await sio.emit("patient_remove", {"is_remove": True},
                               to=await redis.hget(REDIS_ONLINE_USER, str(patient_id)))
                pass
        finally:
            db.close()