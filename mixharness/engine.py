import asyncio
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from dotenv import dotenv_values
from filelock import FileLock
from markdown_it import MarkdownIt

from .agent_settings import (AUTO_CLIENT_CONTEXT_WINDOW, AgentSettings, PERMISSIONS, SPEEDS,
                             available_speeds, selected_skills, shared_input, skill_catalog)
from .catalog import ModelCatalog
from .clients import CLIENTS, ClientCatalog, CodexTurnError, antigravity_turn, private_directory, workflow_turn
from .providers import FUNCTIONS, GuidanceReply, google_quick, google_turn, openai_turn, tool_names
from . import video_review, workspace
from .video_links import video_link_tokens
from .attachments import MAX_IMAGE_TOTAL, MAX_ITEMS, video_mime
from .reasoning import api_levels, group_for, model_available, resolve_choice, select_daybreak_model
from .shared_window import LABELS as WINDOW_LABELS, WINDOW_FUNCTIONS, WindowShares
from .store import CHAT_JOBS, PROVIDERS, Store, Superseded, _antigravity_base_model, accepts_guidance, new_id, now, pack


MAX_SUPERVISION_TURNS = 6
MAX_SUPERVISION_VIDEO_CALLS = 4
SUPERVISION_READS = ('read_file', 'read_artifact', 'inspect_video_frames')
SUPERVISION_SKIPPED = '已按用户引导跳过监工审查（未完成核查），报告将基于现有证据。'
_SKIP_REVIEW = re.compile(r'(?:^|[，,。！!；;、\n])\s*(?:(?:请|现在|你|先)\s*)*'
                          r'(?:(?:跳过|结束|停止|不用|取消)(?:监工|审查)|(?:你)?别(?:在那)?(?:一直|再)查|'
                          r'不要再查|直接(?:撰)?写报告)')


def _wants_skip_supervision(text):
    # 明确的工作切换才取消任务；引用、条件和否定指令不做自动切换。
    plain = re.sub(r'```[\s\S]*?```|`[^`]*`|“[^”]*”|「[^」]*」|"[^"]*"|(?m:^[ \t]*>[^\n]*)', '', text)
    if re.search(r'不要跳过|别跳过|不(?:要|用)取消|先别写报告|不(?:要|能)直接|审查完再|查完再|(?:仍需|还要|继续)查|先查完', plain):
        return False
    return bool(_SKIP_REVIEW.search(plain))


def _checked(call):
    result = call.get('result')
    return isinstance(result, dict) and bool(result) and not any(
        field in result for field in ('error', 'cancelled', 'duplicate', 'limit_reached'))


@contextmanager
def open_engine(project, home):
    home.mkdir(parents=True, exist_ok=True)
    with FileLock(home / "service.lock", timeout=0):
        store = Store(home / "sessions.sqlite3")
        try:
            yield Engine(store, home, project)
        finally:
            store.db.close()


class Engine:
    def __init__(self, store, home, project):
        self.store = store
        self.home = home
        self.project = project
        self.windows = WindowShares(self)
        self.active = {}
        self.stopping = {}
        self.activity = {}
        self.steering = {}
        self.steer_workers = {}
        self.narration = {}
        self.previews = {}
        self.job_images = {}
        self.changes = {}
        self.file_operations = {}
        self.closing_jobs = {}
        self.cleanup_signal = asyncio.Event()
        self.catalogs = {}
        self.config_revision = 0
        self.config_error = ""
        self.client_catalogs = {p: ClientCatalog(c) for p, c in CLIENTS.items()}
        self.client_locks = {}
        self.approval_waiters = {}
        self.disk_bloat_threshold = workspace.DISK_BLOAT_ALERT_BYTES
        record = self.store.rows("SELECT value FROM preferences WHERE key='agent'")
        self.settings = AgentSettings.model_validate_json(record[0]["value"]) if record else AgentSettings()
        self.signal = asyncio.Event()
        self.reload_config()

    def reload_config(self):
        path = self.project / ".env"
        values = dotenv_values(path)
        config = {**values, **os.environ}
        keys, sources = {}, {}
        for provider, names in (("gemini", ("GEMINI_API_KEY", "GOOGLE_API_KEY")), ("openai", ("OPENAI_API_KEY",))):
            keys[provider], sources[provider] = "", ""
            for source, mapping in (("环境变量", os.environ), (str(path), values)):
                found = next((k for k in names if (mapping.get(k) or "").strip()), None)
                if found:
                    keys[provider] = mapping[found].strip()
                    sources[provider] = source + " · " + found
                    break
        configured = config.get("MIXHARNESS_WORKSPACE")
        root = (self.project / Path(configured).expanduser()).resolve() if configured else None
        if root and not root.is_dir():
            raise ValueError("MIXHARNESS_WORKSPACE 必须指向已存在的项目目录")
        commands = workspace.check_commands(self.project / "mixharness.toml")
        self.keys, self.key_sources = keys, sources
        self.workspace, self.commands = root, commands
        for provider, key in self.keys.items():
            if provider not in self.catalogs or self.catalogs[provider].key != key:
                self.catalogs[provider] = ModelCatalog(provider, key)
        self.check_python = config.get("MIXHARNESS_PYTHON")
        self.config_revision += 1
        self.config_error = ""
        self.config_stamp = self.configuration_stamp()
        self.signal.set()

    def configuration_stamp(self):
        result = []
        for path in (self.project / ".env", self.project / "mixharness.toml"):
            try:
                info = path.stat()
                result.append((info.st_mtime_ns, info.st_size, info.st_ino))
            except FileNotFoundError:
                result.append(None)
        return result

    async def monitor_config(self):
        while True:
            await asyncio.sleep(1)
            stamp = self.configuration_stamp()
            if stamp != self.config_stamp:
                try:
                    self.reload_config()
                except (OSError, ValueError) as exc:
                    self.config_stamp = stamp
                    self.config_revision += 1
                    self.config_error = str(exc)

    def model_choice(self, backend, provider, model, effort):
        if backend == "clients":
            catalog = self.client_catalogs[provider]
            group = group_for(catalog.groups, model)
            if group:
                return resolve_choice(group, model, effort)
            if catalog.error:
                raise ValueError(catalog.error)
            if catalog.groups or effort:
                raise ValueError(catalog.error or catalog.view()["client"] + " 没有提供所选模型或档位")
        elif effort and effort not in api_levels(provider, model):
            raise ValueError(model + " 不支持思考强度 " + effort)
        return model, effort or ""

    def resolve_models(self, backend, models, efforts, *, recipient=None):
        if recipient and recipient not in CHAT_JOBS:
            raise ValueError("请选择 Gemini 或 GPT")
        choices = {}
        for provider in CLIENTS:
            model = models[provider]
            if backend == "clients" and recipient and provider != recipient and model not in self.client_catalogs[provider].labels:
                choices[provider] = ("", "")
            else:
                choices[provider] = self.model_choice(backend, provider, model, (efforts or {}).get(provider))
        return {p: m for p, (m, _) in choices.items()}, {p: e for p, (_, e) in choices.items()}

    def create_session(self, gemini, openai, directory=None, *, project_id=None, standalone=False, backend="api",
                       efforts=None, permission="ask", speed="standard", mode="default", daybreak=False, recipient=None):
        models, efforts = self.resolve_models(backend, {"gemini": gemini, "openai": openai}, efforts, recipient=recipient)
        self.check_daybreak(backend, models["openai"], daybreak)
        self.validate_access(backend, models["openai"], permission, speed)
        sid = new_id()
        selected = directory or (None if standalone else self.workspace)
        if project_id:
            project = self.store.project(project_id)
            if project["archived"]:
                raise ValueError("请先重新打开项目")
            root = Path(project["folders"][0]["path"])
        elif selected:
            project = self.store.open_project(selected)
            project_id = project["id"]
            root = Path(project["folders"][0]["path"])
        else:
            root = self.home / "projects" / sid
            root.mkdir(parents=True)
        return self.store.create(sid, root, models["gemini"], models["openai"], project_id, backend, efforts, permission, speed, mode, daybreak)

    def check_daybreak(self, backend, model, enabled):
        if backend != "clients":
            if enabled:
                raise ValueError("Daybreak 需要本机 Codex 客户端")
            return
        group = group_for(self.client_catalogs["openai"].groups, model)
        if not model_available(group, enabled):
            raise ValueError(f"{model} 不支持当前账户的 Daybreak Blue" if enabled else f"{model} 不支持标准模式")

    def set_daybreak(self, sid, enabled):
        session = self.store.session(sid)
        if session["backend"] != "clients":
            self.check_daybreak(session["backend"], session["openai"], enabled)
            return
        model = select_daybreak_model(self.client_catalogs["openai"].groups, session["openai"], enabled)
        if enabled != session["daybreak"] or model != session["openai"]:
            self.store.set_models(sid, session["gemini"], model, daybreak=enabled)
            self.notify(sid)

    def validate_access(self, backend, model, permission, speed):
        if permission not in PERMISSIONS:
            raise ValueError("未知的权限模式")
        if speed != "standard":
            group = group_for(self.client_catalogs["openai"].groups, model)
            if speed not in SPEEDS or backend != "clients" or speed not in available_speeds(group):
                raise ValueError("Ultrafast 需要 Pro 200 及以上套餐及模型支持" if speed == "ultrafast"
                                 else "当前 Codex 客户端或模型不支持 Fast")

    def set_access(self, sid, permission=None, speed=None):
        session = self.store.session(sid)
        mode = session["permission"] if permission is None else permission
        tier = session["speed"] if speed is None else speed
        self.validate_access(session["backend"], session["openai"], mode, tier if speed is not None else "standard")
        with self.store.db:
            self.store.db.execute("UPDATE sessions SET permission=?,speed=? WHERE id=?", (mode, tier, sid))
            if mode != session["permission"]:
                share = self.windows.bindings.get(sid)
                if share:
                    share.clear_frame()
                self.store.db.execute("DELETE FROM approvals WHERE sid=? AND decision='pending'", (sid,))
                for job, task in self.active.items():
                    if self.store.db.execute("UPDATE jobs SET status='ready' WHERE id=? AND sid=? AND status='running'",
                                             (job, sid)).rowcount:
                        task.cancel()
        self.notify(sid)

    def skill_folders(self, sid=None, pid=None, directory=None):
        if sid:
            return list(self.sources(self.store.session(sid)).folders.values())
        if pid:
            return [Path(f["path"]) for f in self.store.project(pid)["folders"]]
        return [Path(directory).resolve() if directory else self.workspace or self.project]

    def settings_for(self, folders):
        local = [name for f in folders for name in self.settings.project_skills.get(str(f), [])]
        return self.settings.model_copy(update={"skills": list(dict.fromkeys([*self.settings.skills, *local]))})

    def save_settings(self, updates, sid=None, pid=None, directory=None):
        settings = AgentSettings.model_validate({**self.settings.model_dump(), **updates})
        settings.skill_dirs = list(dict.fromkeys(str(Path(d).expanduser().resolve()) for d in settings.skill_dirs))
        for directory in settings.skill_dirs:
            if not Path(directory).expanduser().is_dir():
                raise ValueError("技能目录不存在：" + directory)
        folders = self.skill_folders(sid, pid, directory)
        if "skills" in updates:
            catalog = skill_catalog(settings, folders)
            selected_skills(settings, folders)
            project_skills = dict(settings.project_skills)
            for folder in folders:
                project_skills.pop(str(folder), None)
            shared = []
            for name in settings.skills:
                path = Path(catalog[name]["path"])
                project = next((f for f in folders if path.is_relative_to((f / ".agents/skills").resolve())), None)
                if project:
                    project_skills.setdefault(str(project), []).append(name)
                else:
                    shared.append(name)
            settings.skills, settings.project_skills = shared, project_skills
        else:
            selected_skills(settings, folders)
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO preferences VALUES('agent',?)", (settings.model_dump_json(),))
        self.settings = settings
        self.config_revision += 1
        self.notify(sid or "")

    async def wait_approval(self, job, source, title, detail, identifier):
        sid = job["sid"]
        with self.store.db:
            self.store.db.execute("INSERT OR IGNORE INTO approvals(id,sid,job,source,title,detail,at) VALUES(?,?,?,?,?,?,?)",
                                  (identifier, sid, job["id"], source, title, detail, now()))
        decision = self.store.one("SELECT decision FROM approvals WHERE id=?", identifier)["decision"]
        if decision != "pending":
            return decision == "allow"
        future = asyncio.get_running_loop().create_future()
        self.approval_waiters[identifier] = future
        self.notify(sid)
        try:
            return await future
        finally:
            self.approval_waiters.pop(identifier, None)
            if source != "MixHarness":
                with self.store.db:
                    self.store.db.execute("UPDATE approvals SET decision='expired' WHERE id=? AND decision='pending'", (identifier,))
            self.notify(sid)

    def decide(self, sid, identifier, allow):
        with self.store.db:
            changed = self.store.db.execute("UPDATE approvals SET decision=? WHERE sid=? AND id=? AND decision='pending' "
                                            "AND job IN (SELECT id FROM jobs WHERE status IN ('ready','running','waiting','needs_key'))",
                                            ("allow" if allow else "deny", sid, identifier)).rowcount
            if not changed:
                raise ValueError("这项审批请求已经结束")
            action = self.store.one("SELECT source,title FROM approvals WHERE id=?", identifier)
            self.store.event(sid, "progress", "system", ("已批准" if allow else "已拒绝") + " · " + action["source"]
                             + " · " + action["title"], {"approval": identifier, **action})
        future = self.approval_waiters.get(identifier)
        if future and not future.done():
            future.set_result(allow)
        self.notify(sid)

    async def native_approval(self, job, source, title, details):
        if job["kind"] in ("proposal", "goal_check", "side") or job["payload"].get("review") or job["payload"].get("read_only"):
            return False
        if self.store.session(job["sid"])["permission"] != job["permission"]:
            return False
        if self.store.job(job["id"])["guide_seq"] > job["guide_seq"]:
            return False
        if job["permission"] == "full":
            return True
        return await self.wait_approval(job, source, title, json.dumps(details, ensure_ascii=False, indent=2), new_id())

    async def authorize_tool(self, job, call, title, detail, routine=False):
        session = self.store.session(job["sid"])
        if session["permission"] == "full" or (routine and session["permission"] == "auto"):
            return
        identity = [job["id"], call["cursor"], call["cid"], detail]
        if job.get("approval_epoch"):
            identity.append(job["approval_epoch"])
        key = workspace.digest(pack(identity).encode())
        if not await self.wait_approval(job, "MixHarness", title, detail, key):
            raise ValueError("用户已拒绝这次操作：" + title)
        await self.gate(job)

    def sources(self, session):
        if session["project_id"]:
            folders = self.store.project(session["project_id"])["folders"]
            return workspace.Sources({f["alias"]: Path(f["path"]) for f in folders})
        return workspace.Sources({"本地": Path(session["workspace"])})

    def checks(self, sources):
        return {alias: workspace.check_commands(root / "mixharness.toml", self.commands)
                for alias, root in sources.folders.items()}

    def submit(self, sid, text, client_id, *, draft=None, attachments=(), intent="auto", recipient=None):
        if len(text) > 120000:
            raise ValueError("单条消息上限为 120,000 字符")
        store = self.store
        if recipient:
            result = store.chat_message(sid, recipient, text, client_id, draft, attachments)
            self.notify(sid)
            return result
        skipped = set()
        with store.db:
            duplicate = store.rows("SELECT seq FROM events WHERE sid=? AND client_id=?", sid, client_id)
            if duplicate:
                return duplicate[0]["seq"], False
            resumed = intent != "revise" and store.continue_jobs(sid)
            jobs = [j for j in store.active_jobs(sid) if j["kind"] not in CHAT_JOBS.values()]
            guide = bool(resumed and jobs) or intent == "steer" or intent == "auto" and any(accepts_guidance(j) for j in jobs)
            if (resumed and intent == "auto" and text.strip().casefold() in ("继续", "继续任务", "continue")
                    and not attachments and not (draft and store.inputs.metadata(draft))):
                guide = False
                seq = store.event(sid, "message", "user", text, {"continue": True}, client_id)
            elif not guide:
                seq = store._message(sid, text, client_id, draft, attachments)
            else:
                if not jobs:
                    raise ValueError("当前会话没有可以引导的任务")
                approvals = {a["job"] for a in store.approvals(sid)}
                seq = store.guide_message(sid, text, client_id, jobs, draft, attachments)
                if _wants_skip_supervision(text):
                    for job in jobs:
                        if job['kind'] != 'supervision':
                            continue
                        jid = job['id']
                        skipped.add(jid)
                        store.db.execute("UPDATE jobs SET status='done',draft=?,error='' WHERE id=?",
                                         (SUPERVISION_SKIPPED, jid))
                        store.event(sid, 'progress', 'system', SUPERVISION_SKIPPED,
                                    {'job': jid, 'kind': 'supervision', 'verdict': 'skipped', 'skipped_by_user': True})
                    if skipped:
                        store.wake(sid)
        if guide:
            for job in jobs:
                jid = job["id"]
                if jid in skipped:
                    task = self.active.get(jid)
                    if task and not task.done() and not task.cancelling():
                        task.cancel()
                    continue
                if job["status"] != "running":
                    continue
                if jid in self.steering and jid not in approvals:
                    self.steering[jid].put_nowait((seq, text))
                    self.set_activity(dict(id=jid, sid=sid), "正在发送引导")
                else:
                    self.restart_for_guidance(sid, jid)
        self.notify(sid)
        return seq, True

    def continue_session(self, sid):
        with self.store.db:
            count = self.store.continue_jobs(sid)
        self.notify(sid)
        return count

    def set_choices(self, sid, updates):
        session = self.store.session(sid)
        models = {p: session[p] for p in CLIENTS}
        efforts = dict(session["efforts"])
        for p, (model, effort) in updates.items():
            if effort is None and model == session[p]:
                effort = efforts.get(p, "")
            models[p], efforts[p] = self.model_choice(session["backend"], p, model, effort)
        if "openai" in updates:
            self.check_daybreak(session["backend"], models["openai"], session["daybreak"])
        self.store.set_models(sid, **models, efforts=efforts)
        self.notify(sid)

    def switch_backend(self, sid, backend, models, efforts=None, *, recipient=None):
        if recipient and any(j["kind"] != CHAT_JOBS.get(recipient) for j in self.store.active_jobs(sid)):
            recipient = None
        models, efforts = self.resolve_models(backend, models, efforts, recipient=recipient)
        if backend == "clients":
            for provider, catalog in self.client_catalogs.items():
                if recipient and provider != recipient and not models[provider]:
                    continue
                if models.get(provider) not in catalog.labels:
                    raise ValueError(catalog.error or catalog.view()["client"] + " 没有提供所选模型")
        if self.store.session(sid)["backend"] != backend:
            self.check_daybreak(backend, models["openai"], False)
            self.windows.discard(sid)
        self.store.switch_backend(sid, backend, models, efforts, recipient=recipient)
        self.notify(sid)

    def retry(self, sid, jid, *, read_only=False):
        job = self.store.job(jid)
        if job["sid"] != sid:
            raise KeyError("任务不存在")
        if job["status"] not in ("failed", "needs_key"):
            raise ValueError("该任务当前无需重试")
        if read_only and job["kind"] not in ("engineering", "verification"):
            raise ValueError("只读重试适用于调研和验证任务")
        s = self.store.session(sid)
        chat = job["kind"] in CHAT_JOBS.values()
        if not chat and (s["mode"] == "plan") != (job["kind"] == "proposal"):
            raise ValueError("当前模式无法重试这项任务")
        if not chat and (s["mode"] == "side") != (job["kind"] == "side"):
            raise ValueError("当前模式无法重试这项任务")
        if job["kind"] == "goal_check" and (s["mode"] != "goal" or s["goal_status"] != "active"):
            raise ValueError("请先继续目标，再核对进度")
        with self.store.db:
            if not chat:
                self.store.db.execute("UPDATE sessions SET paused_work=NULL WHERE id=? AND paused_work IS NOT NULL", (sid,))
            if read_only and not job["payload"].get("read_only"):
                self.store.db.execute("UPDATE jobs SET payload=?,cursor=NULL,seen=0 WHERE id=?",
                                      (pack(dict(job["payload"], read_only=True)), jid))
            self.store.db.execute("UPDATE jobs SET status='ready',error='' WHERE id=?", (jid,))
            if job["kind"] in ("verification", "engineering") and s["brief"]["report"] and not self.store.rows(
                "SELECT id FROM jobs WHERE sid=? AND kind='report' AND status IN ('ready','waiting','running','needs_key')", sid
            ):
                report = self.store.enqueue(s, "report")
                self.store.db.execute("UPDATE jobs SET status='waiting' WHERE id=?", (report,))
            self.store.event(sid, "progress", "system", "重新执行任务", {"job": jid})
        self.notify(sid)

    def notify(self, sid):
        if sid in self.windows.bindings and not self.store.db.execute(
                "SELECT 1 FROM sessions WHERE id=? AND archived=0", (sid,)).fetchone():
            self.windows.discard(sid)
        self.changes[sid] = self.changes.get(sid, 0) + 1
        self.signal.set()

    def set_activity(self, job, text):
        if self.activity.get(job["id"]) != text:
            self.activity[job["id"]] = text
            self.notify(job["sid"])

    async def stop_session(self, sid):
        store = self.store
        with store.db:
            session = store.session(sid)
            self.windows.discard(sid)
            jobs = store.active_jobs(sid)
            count = store.stop_jobs(sid, user_requested=True)
            if count and session["goal_status"] == "active":
                store.db.execute("UPDATE sessions SET goal_status='paused',mode='default' WHERE id=?", (sid,))
        previous = self.stopping.get(sid)
        if not count:
            if previous:
                await asyncio.shield(previous)
            self.notify(sid)
            return 0
        pending = [previous] if previous else []
        for job in jobs:
            jid = job["id"]
            self.steering.pop(jid, None)
            task = self.active.get(jid)
            if task is not None and not task.done():
                pending.append(task)
                if not task.cancelling():
                    task.cancel()
        async def finish():
            try:
                await asyncio.gather(*pending, return_exceptions=True)
                if self.stopping.get(sid) is asyncio.current_task() and store.rows(
                        "SELECT 1 FROM sessions WHERE id=? AND paused_work IS NOT NULL", sid):
                    with store.db:
                        store.event(sid, "progress", "system", f"已停止 {count} 项任务", {"stopped": count})
            finally:
                if self.stopping.get(sid) is asyncio.current_task():
                    del self.stopping[sid]
                self.notify(sid)
        stopping = self.stopping[sid] = asyncio.create_task(finish())
        self.notify(sid)
        await asyncio.shield(stopping)
        return count

    def delete_session(self, sid):
        jobs = self.store.delete_session(sid)
        self.windows.discard(sid)
        def closed(task):
            self.closing_jobs[sid].discard(task)
            if not self.closing_jobs[sid]:
                del self.closing_jobs[sid]
            self.cleanup_signal.set()
        for jid in jobs:
            self.steering.pop(jid, None)
            self.previews.pop(jid, None)
            if jid in self.active:
                task = self.active[jid]
                self.closing_jobs.setdefault(sid, set()).add(task)
                task.add_done_callback(closed)
                if not task.cancelling():
                    task.cancel()
        self.notify(sid)
        self.client_locks.pop(sid, None)
        self.cleanup_signal.set()

    async def file_operation(self, sid, operation, *, cancel=None):
        # 记录还在写入的快照和验证副本，待文件操作结束后再清理磁盘。
        task = asyncio.create_task(operation)
        self.file_operations.setdefault(sid, set()).add(task)
        def finished(done):
            self.file_operations[sid].discard(done)
            if not self.file_operations[sid]:
                del self.file_operations[sid]
            if not done.cancelled():
                done.exception()
            self.cleanup_signal.set()
        task.add_done_callback(finished)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if cancel is not None:
                cancel()
                await asyncio.gather(task, return_exceptions=True)
            raise

    async def scan_files(self, sid, operation, *args, **kwargs):
        cancelled = threading.Event()
        scan = asyncio.to_thread(operation, *args, **kwargs, cancelled=cancelled)
        return await self.file_operation(sid, scan, cancel=cancelled.set)

    async def clean_deleted(self):
        while True:
            self.cleanup_signal.clear()
            retry = False
            for row in self.store.rows("SELECT sid FROM session_cleanup"):
                sid = row["sid"]
                if sid in self.file_operations or sid in self.closing_jobs:
                    continue
                try:
                    profile = Path.home() / private_directory(self.home, sid)
                    await asyncio.to_thread(workspace.remove_session_evidence, self.home, sid, profile)
                except OSError:
                    # Windows 文件占用或上一次启动留下的验证进程可暂时持有日志。
                    retry = True
                    continue
                with self.store.db:
                    self.store.db.execute("DELETE FROM session_cleanup WHERE sid=?", (sid,))
            if retry:
                try:
                    await asyncio.wait_for(self.cleanup_signal.wait(), timeout=3)
                except TimeoutError:
                    pass
            else:
                await self.cleanup_signal.wait()

    def describe_inputs(self, items):
        descriptions = self.store.inputs.describe(items)
        for desc, item in zip(descriptions, items):
            if item['kind'] == 'video':
                desc['说明'] = '视觉输入以本次实际附带的时间戳总览图为准；若未收到图片，不要仅凭文件名判断内容。'
        return descriptions

    def image_inputs(self, groups):
        images, size = {}, 0
        for items in reversed(groups):
            for item in reversed(items):
                ident = item['id']
                if ident in images or len(images) >= MAX_ITEMS:
                    continue
                if item['kind'] == 'video':
                    key = 'att:' + ident
                    try:
                        review = video_review.cached_contact_sheet(key) or video_review.probe_and_contact_sheet(
                            self.store.inputs.data(ident), name=item['name'], cache_key=key)
                    except (OSError, ValueError, OverflowError):
                        continue
                    image = dict(item, **review['contact_sheet'], preview_kind='video_overview')
                    image['size'] = len(image['data'])
                elif item['kind'] == 'image' and size + item['size'] <= MAX_IMAGE_TOTAL:
                    image = dict(item, data=self.store.inputs.data(ident), preview_kind='image')
                else:
                    continue
                if size + image['size'] <= MAX_IMAGE_TOTAL:
                    images[ident] = image
                    size += image['size']
        return list(reversed(images.values()))

    @staticmethod
    def _merge_images(existing, additions):
        kept, size = [], 0
        for img in reversed([*existing, *additions]):
            n = len(img['data'])
            if size + n <= MAX_IMAGE_TOTAL and len(kept) < MAX_ITEMS:
                kept.append(img)
                size += n
        return kept[::-1]

    def attach_job_images(self, job, request):
        if frames := self.job_images.get(job['id']):
            request['images'] = self._merge_images(request.get('images', []), frames)

    def restart_for_guidance(self, sid, jid):
        with self.store.db:
            changed = self.store.db.execute("UPDATE jobs SET status='ready' WHERE sid=? AND id=? AND status='running'",
                                            (sid, jid)).rowcount
        task = self.active.get(jid)
        if changed and task and not task.cancelling():
            task.cancel()
        self.notify(sid)

    def remember_interruption(self, job, text, actions=()):
        rows = self.store.rows("SELECT payload FROM jobs WHERE id=? AND status IN ('stopped','ready','needs_key')", job["id"])
        if not rows:
            return
        payload = rows[0]["payload"]
        previous = payload.get("interrupted_turn", {})
        notes = [*previous.get("已完成的客户端操作", []), *actions][-20:]
        partial = text.strip() or previous.get("未完成的回复", "")
        if notes or partial:
            payload["interrupted_turn"] = {"未完成的回复": partial[-3200:], "已完成的客户端操作": notes}
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET payload=? WHERE id=?", (pack(payload), job["id"]))

    async def quick_gemini(self, sid, system_prompt, user_prompt, *, tag="helper", timeout=15):
        """极轻、无历史、无工具的一次性 Gemini 辅助调用，不污染主会话上下文。"""
        session = self.store.session(sid)
        model = session.get("gemini")
        if not model:
            return None
        try:
            async with asyncio.timeout(timeout):
                if session["backend"] == "api":
                    key = self.keys.get("gemini")
                    if not key:
                        return None
                    return await google_quick(key, model, system_prompt, user_prompt)
                helper_job = {"id": new_id(), "sid": sid, "kind": "gemini_chat", "model": model,
                              "permission": "ask", "images": []}
                cwd = next(iter(self.sources(session).folders.values()))
                prompt = f"{system_prompt}\n\n{user_prompt}" if system_prompt else user_prompt
                try:
                    return (await antigravity_turn(self, helper_job, cwd, prompt, preview_text=False, isolated_tag=tag)).strip()
                finally:
                    self.activity.pop(helper_job["id"], None)
        except Exception:
            return None

    def record_codex_progress(self, job, text, *, milestone=False, visible=False, commentary=False):
        jid, sid = job["id"], job["sid"]
        if visible:
            try:
                with self.store.db:
                    self.store.guard(job)
                    if commentary:
                        self.store.event(sid, "message", "openai", text,
                                         {"job": jid, "source": "Codex", "commentary": True, "kind": "commentary"})
                    else:
                        self.store.event(sid, "progress", "openai", text, {"job": jid, "source": "Codex"})
                self.notify(sid)
            except Superseded:
                return
        if job["kind"] not in ("engineering", "verification"):
            return
        state = self.narration.setdefault(jid, {"buffer": [], "last_at": time.monotonic(), "count": 0, "task": None})
        state["buffer"].append(text)
        if len(state["buffer"]) > 20:
            state["buffer"] = state["buffer"][-20:]
        now_t = time.monotonic()
        enough = len(state["buffer"]) >= (3 if milestone else 5)
        if (state["count"] < 4 and enough and (now_t - state["last_at"]) >= 25.0
                and (state["task"] is None or state["task"].done())):
            snippet = "\n".join(state["buffer"][-12:])[:1200]
            state["buffer"].clear()
            state["last_at"] = now_t
            state["count"] += 1
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            state["task"] = loop.create_task(self._narrate_codex(job, snippet))

    async def _narrate_codex(self, job, snippet):
        jid, sid = job["id"], job["sid"]
        system = "你是进度播报员。根据 Codex 最近的一批操作日志，用 1~2 句简短大白话（不超过 70 字）告诉用户它当前在查什么或推进到哪一步，不要照抄文件名列表，不要客套。"
        user = f"任务：{job['title'][:200]}\n最近日志：\n{snippet}"
        summary = await self.quick_gemini(sid, system, user, tag="narrate", timeout=15)
        if not summary:
            return
        line = " ".join(summary.splitlines()).strip()[:180]
        if not line:
            return
        try:
            with self.store.db:
                self.store.guard(job)
                self.store.event(sid, "message", "gemini", line,
                                 {"job": jid, "source": "Gemini", "narration": True, "kind": "narration"})
            self.notify(sid)
        except Superseded:
            return

    async def gemini_coordinate_guidance(self, job, seq, text):
        """用户发送引导时，让 Gemini 参与协同：向用户简短确认、整理给 Codex 的指令，并同步报告侧补充要求。"""
        jid, sid = job["id"], job["sid"]
        session = self.store.session(sid)
        schema = pack(GuidanceReply.model_json_schema())
        system = ("你是双模型协作中的 Gemini 协调者。用户在 GPT 正在执行工程任务时发起了中途引导。"
                  "请严格返回符合下方 JSON Schema 的 JSON 对象，不要输出多余文字：\n" + schema)
        brief_text = pack(session["brief"])[:800]
        user = f"当前需求摘要：{brief_text}\n正在执行的任务：{job['title']}\n用户最新引导：{text}"
        raw = await self.quick_gemini(sid, system, user, tag="guide", timeout=15)
        if not raw:
            return None
        cleaned = raw.strip()
        if cleaned.startswith("~~~") or cleaned.startswith("```"):
            blocks = MarkdownIt().parse(cleaned)
            if len(blocks) == 1 and blocks[0].type == "fence":
                cleaned = blocks[0].content
        try:
            parsed = GuidanceReply.model_validate_json(cleaned)
        except Exception:
            return None
        try:
            with self.store.db:
                self.store.guard(job)
                self.store.event(sid, "progress", "gemini", "Gemini 协同引导 · " + parsed.ack[:200],
                                 {"job": jid, "guide_seq": seq, "source": "Gemini"})
                if parsed.report_note.strip():
                    current = self.store.session(sid)
                    brief = dict(current["brief"])
                    note = parsed.report_note.strip()
                    brief["report"] = (brief["report"] + "\n补充要求：" + note) if brief.get("report") else note
                    self.store.db.execute("UPDATE sessions SET brief=? WHERE id=?", (pack(brief), sid))
            self.notify(sid)
        except Superseded:
            return None
        return parsed.codex_instruction.strip()

    def register_steering(self, job, send):
        jid, sid = job["id"], job["sid"]
        queue = self.steering[jid] = asyncio.Queue()

        async def deliver():
            while True:
                seq, text = await queue.get()
                items = self.store.inputs.for_session(sid, seq - 1).get(seq, [])
                coordinated = None
                if PROVIDERS[job["kind"]] == "openai" and job["kind"] in ("engineering", "verification"):
                    self.set_activity(job, "Gemini 正在协同整理引导")
                    coordinated = await self.gemini_coordinate_guidance(job, seq, text)
                message = "用户对当前任务的最新引导。请调整接下来的工作，并保留原有的回复格式。\n" + text
                if coordinated:
                    message += "\nGemini 协同整理后的执行要点：\n" + coordinated
                if items:
                    message += "\n本条消息的附件：" + pack(self.describe_inputs(items))
                try:
                    async with asyncio.timeout(12):
                        await send(message, self.image_inputs([items]))
                except Exception:
                    # 引导已持久化。客户端拒收或断线时，用原任务重新读取引导。
                    if self.steering.get(jid) is queue:
                        self.restart_for_guidance(sid, jid)
                    return
                job["guide_seq"] = seq
                if self.steering.get(jid) is not queue:
                    return
                with self.store.db:
                    client = "Codex" if job["backend"] == "clients" else "OpenAI"
                    self.store.event(sid, "progress", "system", client + " 已接收本轮引导",
                                     {"job": jid, "guide_seq": seq, "source": client})
                self.set_activity(job, "已接收引导，正在继续任务")
        self.steer_workers[jid] = asyncio.create_task(deliver())

    async def serve(self):
        cleanup = asyncio.create_task(self.clean_deleted())
        config = asyncio.create_task(self.monitor_config())
        try:
            while True:
                self.signal.clear()
                for jid, task in list(self.active.items()):
                    if task.done():
                        del self.active[jid]
                        if not task.cancelled():
                            task.result()
                    elif not task.cancelling() and not self.store.rows("SELECT 1 FROM jobs WHERE id=? AND status NOT IN ('obsolete','stopped')", jid):
                        task.cancel()
                ready = self.store.rows(
                    "SELECT j.*,s.backend FROM jobs j JOIN sessions s ON s.id=j.sid "
                    "WHERE j.status IN ('ready','needs_key') AND (j.kind IN ('plan','goal_check','gemini_chat','gpt_chat') OR s.planned=s.revision) "
                    "ORDER BY (j.kind='plan') DESC,j.rowid"
                )
                for job in ready:
                    if job["id"] in self.active or job["sid"] in self.stopping:
                        continue
                    provider = PROVIDERS[job["kind"]]
                    if job["backend"] == "api" and not self.keys[provider]:
                        if job["status"] != "needs_key":
                            self.set_status(job, "needs_key")
                        continue
                    if job["kind"] in CHAT_JOBS.values() and self.store.db.execute(
                            "SELECT 1 FROM jobs WHERE sid=? AND kind IN ('gemini_chat','gpt_chat') AND status='running'",
                            (job["sid"],)).fetchone():
                        continue
                    if job["kind"] == "verification" and self.store.rows(
                        "SELECT id FROM jobs WHERE sid=? AND kind='engineering' AND status IN ('ready','running')",
                        job["sid"],
                    ):
                        continue
                    if len(self.active) >= 6 and job["kind"] != "plan":
                        break
                    self.set_status(job, "running")
                    task = asyncio.create_task(self.execute(job, self.keys[provider]))
                    task.add_done_callback(lambda _: self.signal.set())
                    self.active[job["id"]] = task
                await self.signal.wait()
        finally:
            cleanup.cancel()
            config.cancel()
            for task in self.active.values():
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(cleanup, config, *self.active.values(), *self.stopping.values(), return_exceptions=True)
            for sid in tuple(self.windows.bindings):
                self.windows.discard(sid)

    def set_status(self, job, status):
        with self.store.db:
            self.store.db.execute("UPDATE jobs SET status=? WHERE id=?", (status, job["id"]))
        self.notify(job["sid"])

    @staticmethod
    def media_path(sources, path):
        path = Path(path)
        if path.is_absolute():
            for folder in sources.folders.values():
                for root in (folder, folder.resolve()):
                    if path.is_relative_to(root):
                        return workspace.project_path(folder, path.relative_to(root)).resolve()
            raise ValueError('路径超出当前项目目录')
        folder, relative = sources.locate(path)
        return workspace.project_path(folder, relative).resolve()

    def record_reads(self, job, source, paths, *, media_paths=None, viewed=False):
        files = list(dict.fromkeys(paths))
        candidates = []
        sources = self.sources(self.store.session(job['sid']))
        if job['kind'] == 'verification' and job['payload'].get('source'):
            sources = sources.at_snapshot(self.home/'snapshots'/job['sid']/job['payload']['source'])
        for p in (files if media_paths is None else media_paths):
            if video_review.is_image_path(p) or video_review.is_video_path(p):
                try:
                    candidates.append(self.media_path(sources, p))
                except (OSError, ValueError):
                    continue
        previews = video_review.build_media_previews(candidates)
        meta = {'job': job['id'], 'files_read': files, 'source': source}
        if previews:
            meta['media_previews'] = [dict(p, sid=job['sid']) for p in previews]
        with self.store.db:
            self.store.guard(job)
            self.store.event(job['sid'], 'progress', PROVIDERS[job['kind']],
                             source + (' 已查看图片：' if viewed else ' 已读取 ') + '、'.join(files), meta)
        self.notify(job['sid'])

    def record_media_access(self, job, source, paths):
        self.record_reads(job, source, paths, media_paths=paths, viewed=True)

    def record_input_previews(self, job, images):
        previews = []
        for image in images:
            # 仅记录会话附件，不保存临时共享窗口/桌面画面。
            if not image.get('id') or not image.get('preview_kind'):
                continue
            thumb = video_review.make_thumbnail_data(image['data'])
            if thumb:
                previews.append(dict(kind=image['preview_kind'], attachment_id=image['id'], sid=job['sid'],
                                     label=image['name'], name=image['name'], thumb_b64=thumb['b64']))
        if previews:
            with self.store.db:
                self.store.guard(job)
                self.store.event(job['sid'], 'progress', PROVIDERS[job['kind']], '本次模型输入附带的画面',
                                 {'job': job['id'], 'media_previews': previews})
            self.notify(job['sid'])

    def delivery_reviews(self, sources, text, sid):
        paths = {}
        for folder in sources.folders.values():
            for raw in video_link_tokens(text, folder)[1]:
                try:
                    path = self.media_path(sources, raw)
                    if path.is_file():
                        paths[path] = None
                except (ValueError, OSError):
                    continue
        reviews, previews = [], []
        for path in list(paths)[:3]:
            try:
                review = video_review.probe_and_contact_sheet(path)
                reviews.append({k: v for k, v in review.items() if k not in ('thumbnail', 'contact_sheet')})
                previews.append(dict(kind='video_overview', sid=sid, name=path.name, label='总览 · '+path.name,
                                     path=str(path), stamp=review['stamp'], thumb_b64=review['thumbnail']['b64']))
            except (OSError, ValueError, OverflowError) as exc:
                reviews.append(dict(name=path.name, path=str(path), status='error', error=str(exc)))
        return reviews, previews, max(0, len(paths)-3)

    async def gate(self, job):
        while True:
            session = self.store.guard(job)
            if job["kind"] in ("plan", "goal_check", *CHAT_JOBS.values()) or session["revision"] == session["planned"]:
                return session
            await asyncio.sleep(0.1)

    def turn_input(self, job, session, calls):
        if job["kind"] in CHAT_JOBS.values():
            return self.chat_input(job, session, calls)
        if job["kind"] == "supervision":
            return self.supervision_input(job, session, calls)
        # 只有产生此轮工具调用的 API 和模型可以接收原来的调用编号。
        resume = ((calls or (not self.settings.context_window and not session["context_after"])) and job["cursor"] is not None
                  and job["backend"] == job["cursor_backend"] == "api"
                  and job["model"] == job["cursor_model"])
        client_resume = (job["backend"] == "clients" and PROVIDERS[job["kind"]] == "gemini"
                         and bool(session.get("antigravity_session"))
                         and (session.get("antigravity_seen") or 0) > session["context_after"])
        request = dict(job, permission=session["permission"], speed=session["speed"], daybreak=session["daybreak"],
                       context_window=self.settings.context_window)
        if not resume:
            request.update(cursor=None, seen=session["antigravity_seen"] if client_resume else 0)
        sid = job["sid"]
        entries = self.store.rows("SELECT seq,kind,actor,body,meta FROM events WHERE sid=? AND seq>? ORDER BY seq",
                                  sid, request["seen"])
        # 正在执行的工作只在用户下一次提交协作要求后读入期间的直聊。
        last_instruction = self.store.db.execute("SELECT max(seq) FROM events WHERE sid=? AND actor='user' "
                                                "AND json_extract(meta,'$.recipient') IS NULL", (sid,)).fetchone()[0] or 0
        entries = [e for e in entries if not e["meta"].get("recipient") or e["seq"] < last_instruction]
        # 当前需求始终完整传入，较长的输出可通过持久化成果按需取回；跳过临时的进度解读与过程说明以节省 token。
        history = [{"seq": e["seq"], "from": e["actor"], "type": e["kind"],
                    "text": e["body"] if e["actor"] == "user" else e["body"][:4200], "details": {k: v for k, v in e["meta"].items() if k != "media_previews"}}
                   for e in entries if e["seq"] > session["context_after"]
                   and not e["meta"].get("narration") and not e["meta"].get("commentary")]
        works = [{"id": w["id"], "kind": w["kind"], "status": w["status"], "title": w["title"],
                  "error": (w["error"] or "")[:600]}
                 for w in reversed(self.store.rows(
                     "SELECT id,kind,status,title,error FROM jobs WHERE sid=? AND status!='obsolete' "
                     "AND kind NOT IN ('gemini_chat','gpt_chat') ORDER BY rowid DESC LIMIT 20", sid))]
        assets = self.store.rows("SELECT id,name,digest,meta FROM artifacts WHERE sid=? ORDER BY rowid DESC LIMIT 24", sid)
        draft = self.store.rows("SELECT draft FROM jobs WHERE sid=? AND kind='report' AND draft!='' AND status NOT IN ('obsolete','stopped') "
                                "ORDER BY rowid DESC LIMIT 1", sid)
        # 将当前消息、引导、草稿与技能放在前面，大段历史记录放在末尾，避免下游按尾部截断时丢失最新输入。
        context = {"当前需求": session["brief"], "需求版本": session["versions"], "本次任务": job["payload"]}
        if job["kind"] == "plan":
            pending_msgs = self.store.rows(
                "SELECT body FROM events WHERE sid=? AND actor='user' AND NOT COALESCE(json_extract(meta,'$.direct'),0) "
                "AND COALESCE(json_extract(meta,'$.revision'),0)>? ORDER BY seq", sid, session["planned"])
            context["待处理用户消息"] = [e["body"] for e in pending_msgs]
        if job["guide_seq"]:
            context["用户对本任务的引导"] = [e["body"] for e in self.store.rows(
                "SELECT body FROM events WHERE sid=? AND seq>? AND seq<=? AND json_extract(meta,'$.guide')=1 "
                "AND EXISTS(SELECT 1 FROM json_each(events.meta,'$.jobs') WHERE value=?) ORDER BY seq",
                sid, request["seen"], job["guide_seq"], job["id"])]
        if "interrupted_turn" in job["payload"]:
            context["续写要求"] = "从中断处继续，核对当前文件和已完成的操作。未完成的回复仅供参考，按最新用户引导继续工作。"
        if session["mode"] == "goal" and session["objective"]:
            context["持续目标"] = session["objective"]
            context["上次目标核对"] = session["goal_note"]
        attached = self.store.inputs.for_session(sid, max(request["seen"], session["context_after"]))
        latest = next((e["seq"] for e in reversed(history) if e["from"] == "user"), None)
        if attached:
            context["引用说明"] = "引用会话是背景资料。针对附带技能或工具的那条要求，使用所选技能和当前角色可用的工具，并遵守本次会话的操作权限。"
            for event in history:
                seq = event["seq"]
                if seq in attached:
                    descriptions = self.describe_inputs(attached[seq])
                    if seq == latest:
                        context["当前消息附件"] = descriptions
                    else:
                        event["附件"] = descriptions
        if session["context_summary"]:
            context["历史摘要"] = session["context_summary"]
        folders = self.sources(session).folders.values()
        skills = selected_skills(self.settings_for(folders), folders)
        if skills:
            context["用户启用的技能"] = skills
        if not resume and job["draft"]:
            context["已有草稿"] = job["draft"]
        elif draft and job["kind"] == "report" and not job["cursor"]:
            context["已有草稿"] = draft[0]["draft"]
        context["各来源文件夹的验证命令"] = self.checks(self.sources(session))
        context["命令执行说明"] = "以上仅为预设快捷检查，并非白名单；可通过 run_command 或本机终端执行任意 shell、编译、打包、拉起程序与录屏命令。"
        self.windows.prepare_context(job, session, request, context)
        if not resume and job["cursor"]:
            context["本次任务的工具记录"] = self.store.rows(
                "SELECT name,args,result FROM calls WHERE job=? ORDER BY rowid", job["id"])
        context["共享记录"] = history
        context["任务"] = works
        context["可读取的成果"] = assets
        seen = entries[-1]["seq"] if entries else request["seen"]
        limit = self.settings.context_window
        strict = bool(limit)
        if not limit and job["backend"] == "clients":
            limit = AUTO_CLIENT_CONTEXT_WINDOW
        results, text = shared_input(context, calls if resume else [], limit, strict=strict)
        if attached:
            retained = {e["seq"] for e in json.loads(text)["共享记录"]}
            request["images"] = self.image_inputs([items for seq, items in attached.items() if seq == latest or seq in retained])
        self.attach_job_images(job, request)
        self.windows.attach_image(job, request)
        return request, results, text, seen

    def chat_input(self, job, session, calls=()):
        sid, seq = job["sid"], job["payload"]["message_seq"]
        prompt = self.store.one("SELECT body FROM events WHERE sid=? AND seq=?", sid, seq)["body"]
        entries = self.store.rows("SELECT seq,actor,body,json_extract(meta,'$.model') AS model "
                                  "FROM events WHERE sid=? AND kind='message' AND seq>? "
                                  "AND NOT COALESCE(json_extract(meta,'$.narration'),0) "
                                  "AND NOT COALESCE(json_extract(meta,'$.commentary'),0) "
                                  "AND (seq<? OR json_extract(meta,'$.reply_to')<?) ORDER BY seq",
                                  sid, session["context_after"], seq, seq)
        attached = self.store.inputs.for_session(sid, min(seq - 1, session["context_after"]))
        authors = {"user": "用户", "openai": "GPT", "gemini": "Gemini"}
        history = [{"seq": e["seq"], "from": authors.get(e["actor"], e["actor"]),
                    "text": e["body"] if e["actor"] == "user" else e["body"][:4200],
                    **({"model": e["model"]} if e["model"] else {})} for e in entries]
        for entry in history:
            if entry["seq"] in attached:
                entry["附件"] = self.describe_inputs(attached[entry["seq"]])
        # 将本次提问与当前附件放在最前面，历史记录放在末尾，避免上下文过长时最新提问被截断。
        context = {"本次提问": prompt}
        if seq in attached:
            context["当前消息附件"] = self.describe_inputs(attached[seq])
        if job["payload"].get("interrupted_turn"):
            context["中断前的进度"] = job["payload"]["interrupted_turn"]
        if session["context_summary"]:
            context["历史摘要"] = session["context_summary"]
        request = dict(job, cursor=None, permission=session["permission"], speed=session["speed"],
                       daybreak=session["daybreak"], context_window=self.settings.context_window)
        self.windows.prepare_context(job, session, request, context)
        resume = (calls and job["backend"] == job["cursor_backend"] == "api"
                  and job["model"] == job["cursor_model"])
        if resume:
            request["cursor"] = job["cursor"]
        elif job["cursor"]:
            context["本次任务的工具记录"] = self.store.rows(
                "SELECT name,args,result FROM calls WHERE job=? ORDER BY rowid", job["id"])
        context["共享记录"] = history
        limit = self.settings.context_window
        strict = bool(limit)
        if not limit and job["backend"] == "clients":
            limit = AUTO_CLIENT_CONTEXT_WINDOW
        results, text = shared_input(context, calls if resume else [], limit, strict=strict)
        kept = [e["seq"] for e in json.loads(text)["共享记录"]]
        request["images"] = self.image_inputs([attached[i] for i in [*kept, seq] if i in attached])
        self.attach_job_images(job, request)
        self.windows.attach_image(job, request)
        return request, results, text, seq

    def _supervision_turns_used(self, job):
        saved = self.store.db.execute('SELECT COUNT(DISTINCT cursor) FROM calls WHERE job=?', (job['id'],)).fetchone()[0]
        return max(saved, job['payload'].get('supervision_requests', 0))

    def reserve_supervision_request(self, request):
        # 先持久化领取请求额度；取消、崩溃或客户端重试都不能绕过上限。
        with self.store.db:
            self.store.guard(request)
            latest = self.store.job(request['id'])
            used = self._supervision_turns_used(latest)
            if used >= MAX_SUPERVISION_TURNS or latest['guide_seq'] != request['guide_seq']:
                return False
            latest['payload']['supervision_requests'] = used + 1
            self.store.db.execute('UPDATE jobs SET payload=? WHERE id=?', (pack(latest['payload']), request['id']))
            request['payload']['supervision_requests'] = used + 1
        return True

    def finish_supervision(self, job, calls=(), *, exhausted=True):
        for call in calls:
            if call['name'] != 'submit_supervision':
                continue
            try:
                args = FUNCTIONS['submit_supervision'][0].model_validate(call['args']).model_dump()
            except ValueError:
                continue
            with self.store.db:
                if 'job' in call and 'cursor' in call:
                    self.store.tool_result(call, args)
                self.store.apply_supervision(job, args['verdict'], args['summary'], args['issues'])
            return True
        if exhausted:
            with self.store.db:
                self.store.apply_supervision(job, 'escalate', '监工审查已达请求上限，未取得有效结论。',
                                             ['报告仅基于现有证据；未核查的项目仍需人工确认。'])
        return exhausted

    def supervision_input(self, job, session, calls=()):
        sid = job['sid']
        payload = job['payload']
        used = self._supervision_turns_used(job)
        force_verdict = used >= MAX_SUPERVISION_TURNS - 1
        context = {}
        if job['guide_seq']:
            context['用户对本任务的引导'] = [e['body'] for e in self.store.rows(
                "SELECT body FROM events WHERE sid=? AND seq<=? AND json_extract(meta,'$.guide')=1 "
                "AND EXISTS(SELECT 1 FROM json_each(events.meta,'$.jobs') WHERE value=?) ORDER BY seq",
                sid, job['guide_seq'], job['id'])]
        context['审查进度'] = (f'第 {min(used + 1, MAX_SUPERVISION_TURNS)}/{MAX_SUPERVISION_TURNS} 次请求。' +
                             ('仅可提交结论；证据不足请选 escalate。' if force_verdict else
                              '下一次请求只提交结论，请结束查证。' if used == MAX_SUPERVISION_TURNS - 2 else
                              '仅查关键证据，不重复核查；证据足够就提交结论。'))
        checked = self.store.rows(
            "SELECT DISTINCT name,args FROM calls WHERE job=? AND result IS NOT NULL "
            "AND json_type(result,'$.error') IS NULL AND json_type(result,'$.cancelled') IS NULL "
            "AND json_type(result,'$.duplicate') IS NULL AND json_type(result,'$.limit_reached') IS NULL ORDER BY rowid", job['id'])
        if checked:
            context['已核查清单'] = [dict(工具=c['name'], 参数=c['args']) for c in checked[-60:] if c['name'] in SUPERVISION_READS]
        if job.get('draft'):
            context['上轮审查笔记'] = job['draft'][:1200]
        context.update({
            "原始需求": session["brief"],
            "施工红线": payload.get("constraints", []),
            "审查轮次": payload.get("review_round", 0) + 1,
            "真实代码改动": payload.get("git_changes", {}),
            "GPT 交付说明": (payload.get("engineering_output") or "")[:3000],
            "共享记录": [],
        })
        if payload.get("disk_bloat"):
            context["本轮目录体积增量"] = payload["disk_bloat"]
        verifications = self.store.rows(
            "SELECT id,name,meta FROM artifacts WHERE sid=? AND json_extract(meta,'$.kind')='verification' "
            "ORDER BY rowid DESC LIMIT 6", sid)
        if verifications:
            context["可读取的成果"] = verifications
        request = dict(job, cursor=None, permission=session['permission'], speed=session['speed'],
                       daybreak=session['daybreak'], context_window=self.settings.context_window,
                       payload=dict(payload, force_verdict=force_verdict, supervision_turn=used + 1))
        resume = (calls and job['backend'] == job['cursor_backend'] == 'api'
                  and job['model'] == job['cursor_model'])
        ag_resumed = (job['backend'] == 'clients' and payload.get('ag_session') and
                      payload.get('ag_model') == _antigravity_base_model(job['model']))
        if resume:
            request['cursor'] = job['cursor']
        elif ag_resumed:
            context['本次任务的工具记录'] = [{k: c[k] for k in ('name', 'args', 'result')} for c in calls]
        elif job['cursor']:
            context['本次任务的工具记录'] = self.store.rows(
                'SELECT name,args,result FROM calls WHERE job=? ORDER BY rowid DESC LIMIT 12', job['id'])[::-1]
        limit = self.settings.context_window
        strict = bool(limit)
        if not limit and job['backend'] == 'clients':
            limit = AUTO_CLIENT_CONTEXT_WINDOW
        if (reviews := payload.get('video_reviews')) and not ag_resumed:
            context['本轮交付视频视觉概览'] = reviews
            sources = self.sources(session)
            for entry in reviews:
                if entry.get('status') == 'error':
                    continue
                try:
                    path = self.media_path(sources, entry['path'])
                    if entry['stamp'] != video_review.file_stamp(path):
                        raise ValueError('交付后文件已更换')
                    sheet = video_review.probe_and_contact_sheet(path)['contact_sheet']
                    request.setdefault('images', []).append(sheet)
                except (ValueError, KeyError, OSError) as exc:
                    context.setdefault('未附带的画面', []).append(f"{entry['name']}：{exc}")
            if payload.get('omitted_videos'):
                context['省略的视频数量'] = payload['omitted_videos']
        self.attach_job_images(job, request)
        results, text = shared_input(context, calls if resume else [], limit, strict=strict)
        return request, results, text, 0

    def route_is_current(self, job):
        return self.store.db.execute(
            "SELECT 1 FROM jobs j JOIN sessions s ON s.id=j.sid WHERE j.id=? AND j.model=? AND j.effort=? AND s.backend=?",
            (job["id"], job["model"], job["effort"], job["backend"]),
        ).fetchone() is not None

    async def verify_source(self, job):
        sources = self.sources(self.store.session(job["sid"]))
        payload = job["payload"]
        if "source" not in payload:
            version = await self.scan_files(job["sid"], workspace.snapshot, sources, self.home / "snapshots" / job["sid"], self.home)
            await self.gate(job)
            payload["source"] = version
            if payload.get("review"):
                commands = workspace.ReviewCommands()
                review = asyncio.to_thread(workspace.review_changes, sources, self.home, commands=commands)
                payload["git_changes"] = await self.file_operation(job["sid"], review, cancel=commands.stop)
                await self.gate(job)
            with self.store.db:
                self.store.db.execute("UPDATE jobs SET payload=? WHERE id=?", (pack(job["payload"]), job["id"]))
        return self.home / "snapshots" / job["sid"] / job["payload"]["source"]

    async def check_report_sources(self, job, session):
        checks = self.store.rows("SELECT * FROM jobs WHERE sid=? AND kind='verification' AND status='done'", job["sid"])
        relevant = [c for c in checks if "source" in c["payload"] and
                    all(session["versions"][k] == v for k, v in c["basis"].items())]
        if not relevant:
            return
        current = await self.scan_files(job["sid"], workspace.fingerprint, self.sources(session), exclude=self.home)
        await self.gate(job)
        with self.store.db:
            for check in relevant:
                if check["payload"]["source"] == current or self.store.job(check["id"])["status"] != "done":
                    continue
                self.store.db.execute("UPDATE jobs SET status='obsolete' WHERE id=?", (check["id"],))
                del check["payload"]["source"]
                child = self.store.enqueue(session, "verification", check["payload"], check["title"])
                self.store.event(job["sid"], "progress", "system", "文件已变动，正在重新验证", {"job": child})

    async def execute(self, job, key):
        jid, sid = job["id"], job["sid"]
        try:
            session = await self.gate(job)
            sources = self.sources(session)
            if job["kind"] == "engineering" and not job["payload"].get("read_only") and "disk_baseline" not in job["payload"]:
                try:
                    baseline = await asyncio.to_thread(workspace.measure_workspace_entries, sources, self.home)
                except Exception:
                    baseline = {}
                await self.gate(job)
                job["payload"]["disk_baseline"] = baseline
                with self.store.db:
                    self.store.db.execute("UPDATE jobs SET payload=? WHERE id=?", (pack(job["payload"]), jid))
            if job["kind"] == "verification":
                self.set_activity(job, "正在核对项目快照")
                sources = sources.at_snapshot(await self.verify_source(job))
            calls = self.store.calls(job)
            if job['kind'] == 'supervision':
                exhausted = self._supervision_turns_used(job) >= MAX_SUPERVISION_TURNS
                pending = [c for c in calls if c['result'] is None]
                if self.finish_supervision(job, pending, exhausted=exhausted):
                    return
            # 恢复已保存的调用：数据库只有描述，不能把上一进程的抽帧文字冒充当前的图片输入。
            for call in calls:
                saved = call['result'] or {}
                if call['name'] == 'inspect_video_frames' and saved.get('frames'):
                    try:
                        args = FUNCTIONS[call['name']][0].model_validate(call['args']).model_dump()
                        await self.inspect_frames(job, args, sources, saved.get('stamp'))
                    except (ValueError, OSError, KeyError) as exc:
                        with self.store.db:
                            self.store.guard(job)
                            self.store.tool_result(call, {'error': '恢复抽帧失败：'+str(exc)})
            ordered_calls = sorted(calls, key=lambda c: 0 if c["name"] == "ask_clarification" else 1)
            for call in ordered_calls:
                if call["result"] is None and not call["child"]:
                    await self.gate(job)
                    self.set_activity(job, "正在处理 " + call["name"])
                    try:
                        await self.tool(job, call, sources)
                    except (ValueError, OSError, KeyError) as exc:
                        await self.gate(job)
                        error = {"tool": call["name"], "error": str(exc)}
                        with self.store.db:
                            self.store.tool_result(call, error)
                            self.store.event(sid, "progress", "system", str(exc), {"job": jid, "tool": call["name"]})
            calls = self.store.calls(job)
            if any(c["result"] is None for c in calls):
                self.set_status(job, "waiting")
                return
            session = await self.gate(job)
            if not self.route_is_current(job):
                self.set_status(job, "ready")
                return
            request, results, context, seen = self.turn_input(job, session, calls)
            if job['kind'] == 'supervision' and not self.reserve_supervision_request(request):
                self.set_status(job, 'ready')
                return
            if not calls and request.get('images'):
                self.record_input_previews(job, request['images'])
            self.previews[jid] = ""

            def preview(text):
                self.previews[jid] += text

            if job["backend"] == "clients":
                self.set_activity(job, "正在连接 " + ("Codex" if PROVIDERS[job["kind"]] == "openai" else "Antigravity"))
                reply = await workflow_turn(self, request, context, next(iter(sources.folders.values())))
            elif PROVIDERS[job["kind"]] == "gemini":
                self.set_activity(job, "正在请求 Gemini API")
                reply = await google_turn(key, request, context, results, preview)
            else:
                self.set_activity(job, "正在请求 OpenAI API")
                reply = await openai_turn(key, request, context, results, preview,
                                          lambda send: self.register_steering(request, send))
            self.steering.pop(jid, None)
            await self.gate(job)
            if self.store.job(jid)["guide_seq"] > request["guide_seq"]:
                self.set_status(job, "ready")
                return
            if (job["backend"] == "clients" and PROVIDERS[job["kind"]] == "gemini"
                    and job["kind"] not in ("gemini_chat", "supervision") and seen > 0):
                with self.store.db:
                    self.store.db.execute(
                        "UPDATE sessions SET antigravity_seen=MAX(antigravity_seen, ?) "
                        "WHERE id=? AND antigravity_session IS NOT NULL", (seen, sid))
            if job["kind"] == "plan":
                self.store.apply_plan(job, reply.model_dump(), reply.reply)
                return
            if job["kind"] == "goal_check" and not reply.calls:
                raise ValueError("目标核对没有返回完成依据或下一步，请恢复目标以重新核对")
            if job['kind'] == 'supervision':
                exhausted = self._supervision_turns_used(self.store.job(jid)) >= MAX_SUPERVISION_TURNS
                if self.finish_supervision(job, reply.calls, exhausted=exhausted):
                    return
                if not reply.calls:
                    raise ValueError('监工审查未调用 submit_supervision 提交结论')
            if not reply.calls and not reply.text.strip():
                raise ValueError("模型没有返回正文或工具调用")
            if job["kind"] == "report" and not reply.calls:
                await self.check_report_sources(job, session)
            supervise_diff = None
            disk_bloat = []
            video_reviews, video_previews, omitted = [], [], 0
            if job["kind"] == "engineering" and not reply.calls and not job["payload"].get("read_only"):
                if "disk_baseline" in job["payload"]:
                    try:
                        after_disk = await asyncio.to_thread(workspace.measure_workspace_entries, sources, self.home)
                        disk_bloat = workspace.detect_workspace_bloat(
                            job["payload"].get("disk_baseline") or {}, after_disk, threshold_bytes=self.disk_bloat_threshold)
                    except Exception:
                        disk_bloat = []
                    await self.gate(job)
                video_reviews, video_previews, omitted = await asyncio.to_thread(self.delivery_reviews, sources, reply.text, sid)
                await self.gate(job)
                if job["payload"].get("supervise") or video_reviews:
                    try:
                        supervise_diff = await self.file_operation(
                            sid, asyncio.to_thread(workspace.review_changes, sources, self.home))
                    except Exception:
                        supervise_diff = {}
                    await self.gate(job)
            if job["kind"] == "verification" and not reply.calls:
                current = await self.scan_files(sid, workspace.fingerprint, self.sources(session), exclude=self.home)
                await self.gate(job)
                if current != job["payload"]["source"]:
                    del job["payload"]["source"]
                    with self.store.db:
                        self.store.db.execute("UPDATE jobs SET cursor=NULL,seen=0,status='ready',draft='',payload=? WHERE id=?",
                                              (pack(job["payload"]), jid))
                        self.store.event(sid, "progress", "system", "文件已变动，正在重新验证", {"job": jid})
                    return
            with self.store.db:
                self.store.guard(job)
                if self.store.job(jid)["guide_seq"] > request["guide_seq"]:
                    self.store.db.execute("UPDATE jobs SET status='ready' WHERE id=?", (jid,))
                    return
                self.store.save_turn(job, reply.cursor, seen, reply.text, reply.calls, backend=job["backend"])
                if reply.calls:
                    self.store.db.execute("UPDATE jobs SET status='ready' WHERE id=?", (jid,))
                elif job["kind"] == "report" and (status := self.store.report_wait_status(sid, seen)):
                    self.store.db.execute("UPDATE jobs SET status=? WHERE id=?", (status, jid))
                    self.store.event(sid, "progress", "gemini", "等待工程或验证结果" if status == "waiting"
                                     else "已收到 GPT 的任务结果，正在更新报告", {"job": jid})
                elif job["kind"] in CHAT_JOBS.values():
                    self.store.finish(job, reply.text, {})
                else:
                    meta = {"kind": job["kind"], "basis": job["basis"], "sources": reply.sources}
                    if job["kind"] == "verification":
                        meta["source"] = job["payload"]["source"]
                    aid = workspace.artifact(self.store, job, job["title"] + ".md", reply.text, meta)
                    evidence = self.store.rows("SELECT id,name,meta FROM artifacts WHERE job=? AND id!=?", jid, aid)
                    if job["kind"] == "verification":
                        evidence = [a for a in evidence if a["meta"].get("source") == job["payload"]["source"]]
                        meta["evidence_status"] = "已记录依据" if evidence or reply.sources else "证据不足"
                    if disk_bloat:
                        summary = "、".join(f"{item['folder']}/{item['entry']} (+{item['delta_human']})" for item in disk_bloat[:5])
                        self.store.event(sid, "progress", "system",
                                         f"检测到本轮项目目录体积膨胀：{summary}，建议清理临时测试产物",
                                         {"job": jid, "disk_bloat": disk_bloat})
                    if supervise_diff is not None:
                        review_round = job["payload"].get("review_round", 0)
                        sup_payload = {
                            "git_changes": supervise_diff,
                            "constraints": job["payload"].get("constraints", []),
                            "review_round": review_round,
                            "engineering_output": reply.text[:3000],
                        }
                        if job["payload"].get("verification_scope"):
                            sup_payload["verification_scope"] = job["payload"]["verification_scope"]
                        if disk_bloat:
                            sup_payload["disk_bloat"] = disk_bloat
                        if video_reviews:
                            sup_payload['video_reviews'] = video_reviews
                        if omitted:
                            sup_payload['omitted_videos'] = omitted
                        sup_jid = self.store.enqueue(self.store.session(sid), 'supervision', sup_payload,
                                                     f'监工审查（第 {review_round + 1} 轮）')
                        if video_previews:
                            self.store.event(sid, 'progress', 'system', '已为 Gemini 视觉评审准备视频总览：' +
                                             '、'.join(p['name'] for p in video_previews),
                                             {'job': sup_jid, 'source': 'MixHarness', 'media_previews': video_previews})
                    self.store.finish(job, reply.text, {"artifact_id": aid, "text": reply.text,
                                      "evidence": evidence, **meta})
        except Superseded:
            return
        except asyncio.CancelledError:
            if job["backend"] == "api":
                self.remember_interruption(job, self.previews.get(jid, ""))
            if self.store.rows("SELECT 1 FROM jobs WHERE id=? AND status='running'", jid):
                self.set_status(job, "ready")
            raise
        except Exception as exc:
            # 在任务边界记录错误，让其他会话继续执行，并把失败交回等待中的报告。
            message = str(exc) or type(exc).__name__
            for secret in self.keys.values():
                if secret:
                    message = message.replace(secret, "[已隐藏]")
            if self.store.rows("SELECT 1 FROM jobs WHERE id=? AND status='running'", jid):
                if self.store.job(jid)["guide_seq"] > job["guide_seq"] or not self.route_is_current(job):
                    self.set_status(job, "ready")
                    return
                if job['kind'] == 'supervision' and self._supervision_turns_used(self.store.job(jid)) >= MAX_SUPERVISION_TURNS:
                    self.finish_supervision(job)
                    return
                with self.store.db:
                    result = {"error": message[:2200]}
                    if isinstance(exc, CodexTurnError):
                        result["diagnostic"] = exc.details
                    self.store.finish(job, message[:2200], result, success=False)
        finally:
            self.job_images.pop(jid, None)
            self.activity.pop(jid, None)
            self.steering.pop(jid, None)
            worker = self.steer_workers.pop(jid, None)
            if worker:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            narrator = (self.narration.pop(jid, None) or {}).get("task")
            if narrator and not narrator.done():
                narrator.cancel()
                await asyncio.gather(narrator, return_exceptions=True)
            self.previews.pop(jid, None)
            self.notify(sid)

    async def inspect_frames(self, job, args, sources, expected=None):
        raw, sid = args['path'], job['sid']
        try:
            attachment = self.store.inputs.media_for_session(sid, raw)
        except KeyError:
            attachment = None
        if attachment:
            if not video_mime(attachment['name']):
                raise ValueError('不是视频附件')
            source, name = self.store.inputs.data(raw), attachment['name']
            location = dict(path='', attachment_id=raw, stamp=None)
        else:
            source = self.media_path(sources, raw)
            if not video_mime(source) or not source.is_file():
                raise ValueError('未找到本项目中的视频或本会话中的视频附件')
            name = source.name
            location = dict(path=str(source), attachment_id='', stamp=video_review.file_stamp(source))
            delivery = next((r for r in job['payload'].get('video_reviews', []) if r['path'] == str(source)), {})
            if (expected and expected != location['stamp']) or (delivery.get('stamp') and delivery['stamp'] != location['stamp']):
                raise ValueError('原视频已被替换，不能沿用之前的画面证据')
        extracted = await asyncio.to_thread(video_review.extract_video_frames, source, args['start_sec'], args['end_sec'],
                                            count=args['count'], name=name)
        await self.gate(job)
        if location['path'] and location['stamp'] != video_review.file_stamp(source):
            raise ValueError('视频在抽帧期间发生变化')
        images, previews, labels = [], [], []
        for frame in extracted['frames']:
            images.append({k: frame[k] for k in ('name', 'mime', 'data')})
            labels.append({k: frame[k] for k in ('timestamp_sec', 'label')})
            previews.append(dict(location, **labels[-1], kind='video_frame', sid=sid, name=name,
                                 thumb_b64=frame['thumb_b64']))
        self.job_images[job['id']] = self._merge_images(self.job_images.get(job['id'], []), images)
        return dict(extracted, path=raw, frames=labels, stamp=location['stamp'],
                    note='请结合本轮实际附带且标有时间戳的画面进行核查。'), previews

    async def tool(self, job, call, sources):
        name = call["name"]
        if name in WINDOW_FUNCTIONS:
            result = await self.windows.execute(job, call)
            scope = "共享桌面" if name.startswith("computer_") else "共享窗口"
            with self.store.db:
                self.store.guard(job)
                self.store.tool_result(call, result)
                self.store.event(job["sid"], "progress", PROVIDERS[job["kind"]], scope + " · " + WINDOW_LABELS[name],
                                 {"job": job["id"], "tool": name, "frame": result["frame"]})
            self.notify(job["sid"])
            return
        if name not in tool_names(job["kind"], job["payload"]):
            raise ValueError(f"当前任务无法使用工具 {name}")
        args = FUNCTIONS[name][0].model_validate(call["args"]).model_dump()
        sid, jid = job["sid"], job["id"]
        st = self.store
        if job['kind'] == 'supervision' and name in SUPERVISION_READS:
            prior = st.rows('SELECT args,result FROM calls WHERE job=? AND name=? AND result IS NOT NULL '
                            'AND NOT (cursor=? AND cid=?) ORDER BY rowid', jid, name, call['cursor'], call['cid'])
            successful = [c for c in prior if _checked(c)]
            blocked = None
            for earlier in successful:
                try:
                    normalized = FUNCTIONS[name][0].model_validate(earlier['args']).model_dump()
                except ValueError:
                    continue
                if normalized == args:
                    blocked = {'duplicate': True, 'note': '本任务已查过该文件或区间；请使用已有证据，不要重复调用。'}
                    break
            if blocked is None and name == 'inspect_video_frames' and len(successful) >= MAX_SUPERVISION_VIDEO_CALLS:
                blocked = {'limit_reached': True, 'note': f'视频细查已达 {MAX_SUPERVISION_VIDEO_CALLS} 次，请根据已有证据收口。'}
            if blocked:
                with st.db:
                    st.guard(job)
                    st.tool_result(call, blocked)
                return
        originals = self.sources(st.session(sid))
        if name == "assess_goal":
            with st.db:
                st.tool_result(call, args)
                st.assess_goal(job, args["status"], args["evidence"], args["next_step"])
            raise Superseded()
        if name == "submit_supervision":
            with st.db:
                st.tool_result(call, args)
                st.apply_supervision(job, args["verdict"], args["summary"], args["issues"])
            raise Superseded()
        if name == "ask_clarification":
            with st.db:
                st.guard(job)
                st.tool_result(call, args)
                st.db.execute("UPDATE jobs SET payload=? WHERE id=?", (pack(dict(job["payload"], needs_input=True)), jid))
                # 严格暂停当前会话内其余非直聊任务，并在目标模式下切为 blocked 等待用户回复，避免继续自行推进。
                st.db.execute(
                    "UPDATE jobs SET status='obsolete' WHERE sid=? AND id!=? "
                    "AND kind NOT IN ('gemini_chat','gpt_chat') "
                    "AND status IN ('ready','running','waiting','needs_key')", (sid, jid))
                st.db.execute(
                    "UPDATE sessions SET goal_status='blocked',goal_note=?,goal_next='' "
                    "WHERE id=? AND mode='goal' AND goal_status='active'", (args["question"], sid))
                st.finish(job, args["question"], {"needs_input": True})
            for other_jid, task in list(self.active.items()):
                if other_jid != jid and not task.done():
                    other = st.rows("SELECT sid,kind FROM jobs WHERE id=?", other_jid)
                    if other and other[0]["sid"] == sid and other[0]["kind"] not in CHAT_JOBS.values():
                        task.cancel()
            raise Superseded()
        if name == "request_verification":
            with st.db:
                st.request_verification(job, call)
            self.notify(sid)
            return
        if name == "draft_section":
            with st.db:
                child = st.enqueue(st.session(sid), "section", args, args["title"])
                st.tool_result(call, {"section_task": child, "title": args["title"]})
                st.event(sid, "progress", "gemini", "开始撰写章节「" + args["title"] + "」", {"job": child})
            self.notify(sid)
            return
        if name == 'inspect_video_frames':
            result, previews = await self.inspect_frames(job, args, sources)
            with st.db:
                st.guard(job)
                st.tool_result(call, result)
                st.event(sid, 'progress', PROVIDERS[job['kind']],
                         f"已截取 {result['name']} 的 {len(previews)} 张画面，供下一轮细查",
                         {'job': jid, 'tool': name, 'media_previews': previews})
            self.notify(sid)
            return
        if name == "list_files":
            paths = await self.scan_files(sid, sources.list_files, self.home)
            result = {"paths": paths[:2000], "total": len(paths), "checks_by_folder": self.checks(originals)}
        elif name in ("read_file", "edit_file"):
            folder, relative = sources.locate(args["path"])
            if name == "edit_file":
                target = workspace.project_path(folder, relative)
                detail = str(target) + "\n\n" + args["content"]
                await self.authorize_tool(job, call, "写入 " + args["path"], detail, routine=True)
            operation = workspace.read_source if name == "read_file" else workspace.edit_source
            result = operation(folder, dict(args, path=relative))
            result["path"] = args["path"]
        elif name == "read_artifact":
            record = st.one("SELECT * FROM artifacts WHERE sid=? AND id=?", sid, args["id"])
            offset = args["offset"]
            result = {"name": record["name"], "text": record["content"][offset:offset + 24000], "meta": record["meta"],
                      "total_chars": len(record["content"])}
        elif name == "save_section":
            result = {"section": args["title"]}
        elif name == "run_check":
            alias = args["folder"] or next(iter(originals.folders))
            if alias not in originals.folders:
                raise ValueError("请选择当前项目的来源文件夹")
            commands = self.checks(originals)[alias]
            if args["name"] not in commands:
                raise ValueError("该名称不在预设验证清单中；如需运行任意 shell、构建、脚本或录屏命令，请改用 run_command 工具")
            command = commands[args["name"]]
            isolated_compile = (st.session(sid)["permission"] == "auto" and command == workspace.DEFAULT_CHECKS["python-compile"]
                                and not self.check_python and not (originals.folders[alias] / ".venv").exists())
            detail = str(originals.folders[alias]) + "\n" + json.dumps(command, ensure_ascii=False)
            await self.authorize_tool(job, call, "运行 " + args["name"], detail, routine=isolated_compile)
            if job["kind"] == "engineering":
                parent = self.home / "snapshots" / sid
                version = await self.scan_files(sid, workspace.snapshot, originals, parent, self.home)
                sources = originals.at_snapshot(parent / version)
            else:
                version = job["payload"]["source"]
            invocation = workspace.digest(pack([jid, call["cursor"], call["cid"], version]).encode())
            source = self.home / "snapshots" / sid / version
            subdirectory = alias if len(originals.folders) > 1 else "."
            self.set_activity(job, "正在运行 " + args["name"])
            result = await workspace.run_check(
                source, self.home / "runs" / sid, commands[args["name"]], invocation=invocation,
                project=originals.folders[alias], python=self.check_python, subdirectory=subdirectory, isolated_compile=isolated_compile)
            result.update(source=version, folder=alias)
        elif name == "run_command":
            alias = args["folder"] or next(iter(originals.folders))
            if alias not in originals.folders:
                raise ValueError("请选择当前项目的来源文件夹")
            cwd = originals.folders[alias]
            detail = str(cwd) + "\n" + args["command"]
            await self.authorize_tool(job, call, "执行命令", detail, routine=False)
            self.set_activity(job, "正在执行命令")
            result = await workspace.run_shell_command(cwd, args["command"])
            result["folder"] = alias
        await self.gate(job)
        with st.db:
            if name == "read_file":
                st.event(sid, "progress", PROVIDERS[job["kind"]], "已读取 " + args["path"],
                         {"job": jid, "files_read": [args["path"]], "source": "MixHarness"})
            if name in ("run_check", "run_command", "save_section", "edit_file") or (name == "read_file" and job["kind"] == "verification"):
                if name == "save_section":
                    title, content = args["title"] + ".md", args["markdown"]
                elif name == "run_check":
                    title, content = args["name"] + ".log", result["output"]
                elif name == "run_command":
                    title, content = "command.log", result["output"]
                else:
                    title = args["path"]
                    content = args["content"] if name == "edit_file" else result["text"]
                meta = {"kind": name, "basis": job["basis"]}
                for field in ("source", "folder", "sha256", "exit_code", "error", "argv", "command", "cwd", "log", "bytes"):
                    if field in result:
                        meta[field] = result[field]
                if "source" in job["payload"]:
                    meta["source"] = job["payload"]["source"]
                aid = workspace.artifact(st, job, title, content, meta)
                result["artifact_id"] = aid
                st.event(sid, "artifact", "gemini" if name == "save_section" else "openai", title,
                         {"job": jid, "artifact_id": aid, **meta})
            st.tool_result(call, result)
        self.notify(sid)
