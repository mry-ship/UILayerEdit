"""Local operator console for the PostgreSQL deployment."""
from contextlib import contextmanager
from copy import copy
import os
import secrets
from typing import Literal

import httpx

from cryptography.fernet import Fernet, InvalidToken
from psycopg.types.json import Jsonb
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, SecretStr, model_validator

from .billing import Quota, Settlement, account_report, change_quota, reconcile
from .auth import EMAIL, digest
from .admin_auth import admin_session
from .providers import ARK_URL, ArkProvider, CompatibleProvider
from .skill_rules import UguiExport, UguiStructure, active_skill, default_skill, expand_revision, skill_documents

# Separate from the screen checkpointer migration lock.
PROVIDER_SETTINGS_LOCK = 499817034


class ProviderSettings(BaseModel):
    kind: Literal["ark", "compatible"] = "ark"
    base_url: str = Field(default=ARK_URL, max_length=2048)
    image_api: Literal["seedream", "edits"] = "seedream"
    video: str = Field(default="", pattern=r"^[A-Za-z0-9._:/-]{0,160}$")
    key: SecretStr | None = None
    vision: str = Field(pattern=r"^[A-Za-z0-9._:/-]{1,160}$")
    image: str = Field(pattern=r"^[A-Za-z0-9._:/-]{1,160}$")
    analysis_cost: int = Field(ge=1, le=100000)
    image_cost: int = Field(ge=1, le=100000)
    review_cost: int = Field(ge=1, le=100000)


    @model_validator(mode="after")
    def validate_endpoint(self):
        if self.kind == "ark":
            self.base_url, self.image_api = ARK_URL, "seedream"
            return self
        if "base_url" not in self.model_fields_set:
            raise ValueError("请填写兼容接口地址。")
        if "image_api" not in self.model_fields_set:
            self.image_api = "edits"
        try:
            url = httpx.URL(self.base_url.strip())
        except httpx.InvalidURL as exc:
            raise ValueError("接口地址无效。") from exc
        if (url.scheme != "https" or not url.host or url.userinfo or "?" in str(url)
                or "#" in str(url) or chr(92) in self.base_url):
            raise ValueError("请填写 HTTPS 接口根地址。")
        self.base_url = str(url).rstrip("/")
        return self


class SkillSettings(BaseModel):
    base: int = Field(ge=0)
    splitting: str = Field(min_length=1, max_length=40000)
    generation: str = Field(min_length=1, max_length=40000)
    structure: UguiStructure | None = None
    export: UguiExport | None = None


class Account(BaseModel):
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def vault():
    try:
        return Fernet(os.environ["GAMEUI_VAULT_KEY"].encode())
    except (KeyError, ValueError):
        raise HTTPException(503, "请在服务端配置有效的密钥加密主密钥。") from None


@contextmanager
def runtime_flow(flow):
    """One provider snapshot per request or claimed job. Never mutate the shared flow."""
    if not hasattr(flow, "dsn") or (flow.provider and flow.provider.fixture):
        yield flow
        return
    with flow.connect() as db:
        row = db.execute("SELECT * FROM gameui_provider WHERE id=1").fetchone()
    if row is None:
        yield flow
        return
    scoped = copy(flow)
    scoped.provider = None
    if row["enabled"]:
        try:
            key = vault().decrypt(bytes(row["cipher"])).decode()
        except InvalidToken:
            raise HTTPException(503, "无法读取供应商配置，请检查服务端加密主密钥。") from None
        args = (key, row["vision"], row["image"], row["analysis_cost"], row["image_cost"], row["review_cost"])
        if row["kind"] == "compatible":
            scoped.provider = CompatibleProvider(*args, base_url=row["base_url"], image_api=row["image_api"])
        else:
            scoped.provider = ArkProvider(*args)
    try:
        yield scoped
    finally:
        if scoped.provider:
            scoped.provider.client.close()
            if scoped.provider.vision_client is not scoped.provider.client:
                scoped.provider.vision_client.close()


def authorize_token(auth: HTTPAuthorizationCredentials):
    token = os.environ.get("GAMEUI_ADMIN_TOKEN", "")
    if len(token) < 32:
        raise HTTPException(503, "管理入口尚未初始化。")
    if not secrets.compare_digest(auth.credentials.encode(), token.encode()):
        raise HTTPException(401, "请输入有效的管理员访问令牌。")


def management_router(flow):
    def authorize(request: Request, auth: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))):
        if admin_session(flow, request):
            return
        if auth is None:
            raise HTTPException(401, "请先登录管理员后台。")
        authorize_token(auth)

    router = APIRouter(prefix="/api/admin", dependencies=[Depends(authorize)])

    @router.get("/billing")
    def billing(email: EMAIL, before: int | None = Query(default=None, gt=0, le=9223372036854775807)):
        return account_report(flow, email=email, before=before)

    @router.put("/billing/quota")
    def quota(body: Quota):
        return change_quota(flow, body)

    @router.post("/billing/attempts/{attempt_id}/settle")
    def settle(attempt_id: str, body: Settlement):
        return reconcile(flow, attempt_id, body)

    @router.get("/overview")
    def overview():
        with flow.connect() as db:
            counts = db.execute("""SELECT (SELECT count(*) FROM gameui_users) AS users,
                (SELECT count(*) FROM gameui_projects) AS projects, (SELECT count(*) FROM gameui_runs) AS runs,
                (SELECT count(*) FROM gameui_jobs) AS jobs""").fetchone()
            provider = db.execute("""SELECT enabled,kind,base_url,image_api,video,vision,image,analysis_cost,image_cost,review_cost
                                     FROM gameui_provider WHERE id=1""").fetchone()
            source = "database" if provider else "environment" if flow.provider else "none"
            if source == "environment":
                adapter = flow.provider
                provider = {"enabled": True, "kind": "ark", "base_url": ARK_URL, "image_api": "seedream", "video": "", "vision": getattr(adapter, "vision_model", None), "image": adapter.image_model,
                            "analysis_cost": adapter.analysis_cost, "image_cost": adapter.image_cost,
                            "review_cost": adapter.review_cost}
            jobs = db.execute("""SELECT j.id,r.state->>'name' AS screen,j.kind,j.status FROM gameui_jobs j
                               JOIN gameui_runs r ON r.id=j.run_id ORDER BY j.id DESC LIMIT 40""").fetchall()
            groups = db.execute("SELECT status,count(*) AS total FROM gameui_jobs GROUP BY status ORDER BY status").fetchall()
            accounts = db.execute("SELECT email,created,password_hash IS NOT NULL AS activated FROM gameui_users ORDER BY id DESC LIMIT 40").fetchall()
            projects = db.execute("""SELECT p.id,p.name,u.email AS owner,count(r.id) AS runs FROM gameui_projects p
                                   LEFT JOIN gameui_users u ON u.id=p.owner_id
                                   LEFT JOIN gameui_runs r ON p.id=r.project_id
                                   GROUP BY p.id,u.email ORDER BY p.name,p.id LIMIT 40""").fetchall()
            runs = db.execute("""SELECT r.id,p.name AS project,r.state->>'name' AS name,r.state->>'status' AS status
                                  FROM gameui_runs r JOIN gameui_projects p ON p.id=r.project_id
                                  ORDER BY r.state->'events'->0->>'time' DESC,r.id LIMIT 40""").fetchall()
            return {"runs": runs, "counts": counts, "provider": provider, "source": source, "jobs": jobs,
                    "queue": groups, "accounts": accounts, "projects": projects}

    @router.put("/provider")
    def save_provider(settings: ProviderSettings):
        raw = settings.key.get_secret_value() if settings.key is not None else None
        if raw is not None and (not 1 <= len(raw) <= 4096 or not raw.isascii() or set(raw) == {'*'} or
                                any(ord(ch) < 33 or ord(ch) > 126 for ch in raw)):
            raise HTTPException(422, "API Key 格式无效。")
        box = vault()
        with flow.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(%s)", (PROVIDER_SETTINGS_LOCK,))
            existing = db.execute("SELECT cipher,kind,base_url FROM gameui_provider WHERE id=1").fetchone()
            if raw is None and (not existing or not existing["cipher"]):
                raise HTTPException(422, "首次保存或停用后重新启用时请输入 API Key。")
            if raw is None and (existing["kind"], existing["base_url"]) != (settings.kind, settings.base_url):
                raise HTTPException(422, "更换供应商或接口地址时请重新输入 API Key。")
            cipher = box.encrypt(raw.encode()) if raw else existing["cipher"]
            db.execute("""INSERT INTO gameui_provider(id,enabled,cipher,kind,base_url,image_api,video,vision,image,analysis_cost,image_cost,review_cost)
                VALUES(1,true,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET enabled=true,cipher=excluded.cipher,
                kind=excluded.kind,base_url=excluded.base_url,image_api=excluded.image_api,video=excluded.video,
                vision=excluded.vision,image=excluded.image,analysis_cost=excluded.analysis_cost,
                image_cost=excluded.image_cost,review_cost=excluded.review_cost""",
                (cipher, settings.kind, settings.base_url, settings.image_api, settings.video,
                 settings.vision, settings.image, settings.analysis_cost, settings.image_cost, settings.review_cost))
        return {"enabled": True}

    @router.delete("/provider")
    def disable_provider():
        with flow.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(%s)", (PROVIDER_SETTINGS_LOCK,))
            db.execute("""INSERT INTO gameui_provider(id,enabled) VALUES(1,false)
                       ON CONFLICT(id) DO UPDATE SET enabled=false,cipher=NULL""")
        return {"enabled": False}

    @router.get("/skill")
    def skill():
        with flow.connect() as db:
            versions = db.execute("SELECT revision,created FROM gameui_skill_versions ORDER BY revision DESC").fetchall()
            return {"active": active_skill(db), "history": versions, "modules": skill_documents()}

    @router.get("/skill/{revision}")
    def skill_version(revision: int):
        if revision == 0:
            return default_skill()
        with flow.connect() as db:
            row = db.execute("""SELECT revision,splitting,generation,structure,ugui_export AS export
                                FROM gameui_skill_versions WHERE revision=%s""",
                             (revision,)).fetchone()
            if not row:
                raise HTTPException(404, "未找到此版本。")
            return expand_revision(row)

    @router.post("/skill", status_code=201)
    def publish(settings: SkillSettings):
        if not settings.splitting.strip() or not settings.generation.strip():
            raise HTTPException(422, "规则内容不能为空。")
        with flow.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(499817033)")
            current = active_skill(db)
            if current["revision"] != settings.base:
                raise HTTPException(409, "规则已有新版本，请刷新后再发布。")
            updated = {"splitting": settings.splitting, "generation": settings.generation,
                       "structure": settings.structure.model_dump() if settings.structure else current["structure"],
                       "export": settings.export.model_dump() if settings.export else current["export"]}
            if all(current[key] == value for key, value in updated.items()):
                return {"revision": current["revision"]}
            return db.execute("""INSERT INTO gameui_skill_versions(splitting,generation,structure,ugui_export)
                              VALUES(%s,%s,%s,%s) RETURNING revision""",
                              (settings.splitting, settings.generation, Jsonb(updated["structure"]),
                               Jsonb(updated["export"]))).fetchone()

    @router.post("/accounts", status_code=201)
    def create_account(account: Account):
        with flow.connect() as db:
            row = db.execute("""INSERT INTO gameui_users(email) VALUES(%s)
                                ON CONFLICT DO NOTHING RETURNING id""", (account.email.lower(),)).fetchone()
            if not row:
                raise HTTPException(409, "该账号已建档。")
            return row

    @router.post("/accounts/recovery")
    def issue_recovery(account: Account):
        code = secrets.token_urlsafe(24)
        with flow.connect() as db:
            row = db.execute("""UPDATE gameui_users SET recovery_digest=%s,recovery_until=now()+interval '15 minutes'
                                WHERE email=%s RETURNING id""", (digest(code), account.email.lower())).fetchone()
            if not row:
                raise HTTPException(404, "未找到该用户档案。")
        return {"code": code}

    @router.post("/projects/{project}/assign")
    def assign_legacy_project(project: str, account: Account):
        with flow.connect() as db:
            db.execute("SELECT id FROM gameui_users WHERE email=%s FOR UPDATE",(account.email.lower(),))
            changed = db.execute("""UPDATE gameui_projects p SET owner_id=u.id FROM gameui_users u
                                    WHERE p.id=%s AND p.owner_id IS NULL AND u.email=%s
                                    AND u.password_hash IS NOT NULL RETURNING p.id""",
                                 (project, account.email.lower())).fetchone()
            if not changed:
                raise HTTPException(409, "请选择未归属项目，并填写已激活账号的邮箱。")
        return changed

    return router
