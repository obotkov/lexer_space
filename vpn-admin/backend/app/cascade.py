"""Cascades: clients connect to one server (the entry) and their traffic goes out to the internet from another (the
exit). Sites see and probe the exit's address, and nothing a client connects to listens there.

A 3x-ui v3 node is a panel of its own: the main panel pushes inbounds and clients to it, while its outbounds and
routing stay in the node's own Xray settings. So the exit gets a service connect (VLESS REALITY) through the main
panel, with a service client on it, and the entry's own Xray gets an outbound to that connect plus a routing rule
that sends the chosen connects into it. The admin can edit the Xray settings of the main panel and of the servers
it installed (it keeps their panel password); a node attached by hand stays out of reach as an entry.

A sync puts back what is missing every few minutes: a reinstalled or replaced entry starts with clean Xray
settings, a replaced exit changes the address in the service client's link.
"""

import asyncio
import copy
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field

from . import connections, db
from .aggregator import overview_cache, pool
from .neterrors import describe
from .xray_links import LinkError, parse
from .xui import XUIClient, XUIError

log = logging.getLogger("vpn-admin.cascade")

CASCADE_EMAIL = "vpn-admin-cascade"
OUTBOUND = "vpn-admin-cascade"  # the outbound's tag in the entry's Xray, and the prefix of its rules' ruleTag
SYNC_EVERY = 300
EXIT_REMARK = "Каскад: выход для {entry}"
# the services answer the address a request came from; the first that answers wins
IP_URLS = ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com")
CHECK_TIMEOUT = httpx.Timeout(20.0, connect=15.0)
# Russian sites go out from the entry: closer, and they see a Russian address instead of a foreign one
RU_DOMAINS = ["geosite:category-ru", "regexp:\\.ru$", "regexp:\\.su$", "regexp:\\.xn--p1ai$"]

_wake = asyncio.Event()
_lock = asyncio.Lock()


class CascadeIn(BaseModel):
    panel_id: int
    entry_node_id: int = Field(ge=0)  # 0: the main panel's own server
    exit_node_id: int = Field(ge=0)
    inbound_ids: list[int] = Field(min_length=1)
    ru_direct: bool = True


class CascadeError(Exception):
    pass


def kick() -> None:
    _wake.set()


def exit_ids(panel_id: int) -> set[int]:
    """The exits' service connects: no user belongs on them, and the check of connects skips them."""
    return {c["exit_inbound_id"] for c in db.list_cascades(panel_id) if c["exit_inbound_id"]}


def roles(panel_id: int) -> dict[int, dict[str, Any]]:
    """inbound id -> its part in a cascade, for the list of connects."""
    out: dict[int, dict[str, Any]] = {}
    for c in db.list_cascades(panel_id):
        for inbound_id in c["inbound_ids"]:
            out[inbound_id] = {"role": "entry", "cascade_id": c["id"], "node_id": c["exit_node_id"]}
        if c["exit_inbound_id"]:
            out[c["exit_inbound_id"]] = {"role": "exit", "cascade_id": c["id"], "node_id": c["entry_node_id"]}
    return out


# ---------- servers ----------

def _job(panel_id: int, node_id: int) -> db.Provision | None:
    """The latest finished install behind a node: its panel password opens the node's own Xray settings."""
    jobs = [p for p in db.list_provisions() if p.panel_id == panel_id and p.node_id == node_id and p.step == "done"
            and p.state != "deleted" and p.secrets.get("password")]
    return max(jobs, key=lambda p: p.id, default=None)


def entry_reason(panel_id: int, node_id: int) -> str:
    """Why a server cannot be an entry, "" if it can."""
    if node_id and not _job(panel_id, node_id):
        return "сервер подключён к панели вручную: у админки нет доступа к его настройкам Xray"
    return ""


async def _entry_client(panel: db.Panel, node_id: int) -> tuple[XUIClient, bool]:
    """The 3x-ui whose Xray settings the entry runs, and whether it is to be closed after use."""
    if not node_id:
        return await pool.get(panel), False
    from . import provision  # it needs nodes, which need this module's neighbours

    job = _job(panel.id, node_id)
    if not job:
        raise CascadeError(entry_reason(panel.id, node_id))
    try:
        return await provision.node_panel(job), True
    except provision.ProvisionError as exc:
        raise CascadeError(f"панель сервера входа: {exc}") from exc


def _names(panel: db.Panel, nodes: list[dict]) -> dict[int, str]:
    return {0: panel.name, **{n.get("id"): n.get("name") or f"узел #{n.get('id')}" for n in nodes}}


def _node_tag(tag: str, node_id: int) -> str:
    """The main panel prefixes a node's inbound tags with n<id>-; the node's own Xray knows them without it."""
    prefix = f"n{node_id}-"
    return tag[len(prefix):] if node_id and tag.startswith(prefix) else tag


# ---------- the entry's Xray settings ----------

def _rules(tags: list[str], ru_direct: bool, direct: str) -> list[dict[str, Any]]:
    rules = []
    if ru_direct and direct:
        rules += [{"type": "field", "ruleTag": f"{OUTBOUND}-ru", "inboundTag": tags, "domain": RU_DOMAINS,
                   "outboundTag": direct},
                  {"type": "field", "ruleTag": f"{OUTBOUND}-ru-ip", "inboundTag": tags, "ip": ["geoip:ru"],
                   "outboundTag": direct}]
    rules.append({"type": "field", "ruleTag": OUTBOUND, "inboundTag": tags, "outboundTag": OUTBOUND})
    return rules


def _ours(rule: dict[str, Any]) -> bool:
    return str(rule.get("ruleTag") or "").startswith(OUTBOUND) or rule.get("outboundTag") == OUTBOUND


def with_cascade(config: dict[str, Any], outbound: dict[str, Any] | None, tags: list[str],
                 ru_direct: bool) -> dict[str, Any]:
    """The Xray settings with this cascade's outbound and rules in place of the old ones; no outbound: without them.
    The rules go after the ones that block (private addresses, torrents: the exit blocks those too) and before the
    rest, which send all traffic out directly."""
    config = copy.deepcopy(config)
    outbounds = [o for o in config.get("outbounds") or [] if o.get("tag") != OUTBOUND]
    routing = config.setdefault("routing", {})
    rules = [r for r in routing.get("rules") or [] if not _ours(r)]
    if outbound:
        direct = next((o.get("tag") for o in outbounds if o.get("protocol") == "freedom" and o.get("tag")), "")
        stops = {"api"} | {o.get("tag") for o in outbounds if o.get("protocol") == "blackhole"}
        at = max((n + 1 for n, r in enumerate(rules) if r.get("outboundTag") in stops), default=0)
        rules[at:at] = _rules(tags, ru_direct, direct)
        outbounds.append({"tag": OUTBOUND, **outbound})
    config["outbounds"] = outbounds
    routing["rules"] = rules
    return config


async def _put_routing(xui: XUIClient, outbound: dict[str, Any] | None, tags: list[str], ru_direct: bool) -> bool:
    """True if the settings changed (3x-ui then restarts Xray: the entry's clients reconnect)."""
    config, test_url = await xui.xray_template()
    wanted = with_cascade(config, outbound, tags, ru_direct)
    if wanted == config:
        return False
    await xui.set_xray_template(wanted, test_url)
    return True


# ---------- the exit ----------

def _free_port(inbounds: list[dict], node_id: int) -> int:
    taken = {i.get("port") for i in inbounds if (i.get("nodeId") or 0) == node_id}
    while True:
        port = secrets.SystemRandom().randint(*connections.PORT_RANGE)  # the install opens this range
        if port not in taken:
            return port


async def _create_exit(xui: XUIClient, c: dict, inbounds: list[dict], entry_name: str, exit_name: str) -> int:
    options = {k: v[0] for k, v in connections.OPTIONS["vless_reality"].items()}
    target = connections.Target(server=exit_name, tls_name="", cert_file="", key_file="", pin_hex="")
    item = {"kind": "vless_reality", "options": options, "port": _free_port(inbounds, c["exit_node_id"]),
            "remark": EXIT_REMARK.format(entry=entry_name)}
    created = await xui.v3_add_inbound(connections.build(item, target, c["exit_node_id"]))
    inbound_id = created.get("id")
    if not inbound_id:
        raise CascadeError("основная панель не создала служебный коннект на сервере выхода")
    db.update_cascade(c["id"], exit_inbound_id=inbound_id)  # before anything else can attach clients to it
    log.info("cascade %s: exit connect %s on port %s", c["id"], inbound_id, item["port"])
    return inbound_id


async def _ensure_client(xui: XUIClient, inbound_id: int) -> None:
    record = next((r for r in await xui.v3_clients() if r.get("email") == CASCADE_EMAIL), None)
    if record is None:
        await xui.v3_add_client({"email": CASCADE_EMAIL, "enable": True, "subId": CASCADE_EMAIL, "limitIp": 0,
                                 "totalGB": 0, "expiryTime": 0, "tgId": 0, "reset": 0, "flow": "xtls-rprx-vision",
                                 "comment": "служебный клиент VPN Admin: каскады, не удалять"}, [inbound_id])
    elif inbound_id not in (record.get("inboundIds") or []):
        result = await xui.v3_bulk_attach([CASCADE_EMAIL], [inbound_id])
        if CASCADE_EMAIL not in (result.get("attached") or []):
            errors = "; ".join(str(e) for e in result.get("errors") or [])
            raise CascadeError(f"служебный клиент не добавлен на сервер выхода: {errors or 'панель отказала'}")


async def _exit_link(xui: XUIClient, inbound_id: int, inbounds: list[dict]):
    from . import probe

    for url in await xui.v3_client_links(CASCADE_EMAIL):
        try:
            link = parse(url)
        except LinkError:
            continue
        inbound = probe._match(link, inbounds)
        if inbound and inbound.get("id") == inbound_id:
            return link
    raise CascadeError("3x-ui не выдала ссылку служебного клиента на сервер выхода")


# ---------- apply, remove ----------

async def _apply(c: dict) -> bool:
    """Bring one cascade to what it should be; True if the entry's Xray settings changed."""
    panel = db.get_panel(c["panel_id"])
    if not panel:
        raise CascadeError("панель удалена из админки")
    xui = await pool.get(panel)
    try:
        await xui.ensure_ready()
        if not xui.is_v3:
            raise CascadeError("каскады работают с 3x-ui v3")
        inbounds = await xui.inbounds()
        names = _names(panel, await xui.v3_nodes())
        by_id = {i.get("id"): i for i in inbounds}
        entry = [by_id[i] for i in c["inbound_ids"] if i in by_id and (by_id[i].get("nodeId") or 0) == c["entry_node_id"]]
        if not entry:
            raise CascadeError("коннектов каскада на сервере входа больше нет: выберите другие или удалите каскад")
        if c["exit_node_id"] not in names:
            raise CascadeError("сервера выхода больше нет в панели")
        exit_inbound = by_id.get(c["exit_inbound_id"])
        if not exit_inbound or (exit_inbound.get("nodeId") or 0) != c["exit_node_id"]:
            await _create_exit(xui, c, inbounds, names.get(c["entry_node_id"], ""), names[c["exit_node_id"]])
            c = db.get_cascade(c["id"]) or c
            inbounds = await xui.inbounds()
            overview_cache.invalidate()
        await _ensure_client(xui, c["exit_inbound_id"])
        link = await _exit_link(xui, c["exit_inbound_id"], inbounds)
    except XUIError as exc:
        raise CascadeError(str(exc)) from exc
    tags = [_node_tag(i.get("tag") or "", c["entry_node_id"]) for i in entry]
    entry_xui, owned = await _entry_client(panel, c["entry_node_id"])
    try:
        changed = await _put_routing(entry_xui, link.outbound, tags, c["ru_direct"])
    except XUIError as exc:
        raise CascadeError(f"настройки Xray сервера входа: {exc}") from exc
    finally:
        if owned:
            await entry_xui.close()
    db.update_cascade(c["id"], error="", applied_at=int(time.time()), inbound_ids=[i["id"] for i in entry])
    if changed:
        log.info("cascade %s: entry routing updated (%d connects)", c["id"], len(tags))
    return changed


async def apply(cascade_id: int) -> dict:
    async with _lock:
        c = db.get_cascade(cascade_id)
        if not c:
            raise CascadeError("каскад удалён")
        try:
            await _apply(c)
        except (CascadeError, OSError) as exc:
            db.update_cascade(cascade_id, error=str(exc))
        return db.get_cascade(cascade_id) or c


async def _remove_parts(c: dict, keep_exit: bool = False) -> list[str]:
    """Take the cascade out of the entry's Xray settings and delete the exit's service connect. What failed is
    returned: the cascade goes from the list anyway (a deleted server cannot be cleaned)."""
    problems = []
    panel = db.get_panel(c["panel_id"])
    if not panel:
        return problems
    try:
        entry_xui, owned = await _entry_client(panel, c["entry_node_id"])
        try:
            await _put_routing(entry_xui, None, [], False)
        finally:
            if owned:
                await entry_xui.close()
    except (CascadeError, XUIError, OSError) as exc:
        problems.append(f"настройки Xray сервера входа не очищены ({exc}): уберите там исходящий «{OUTBOUND}» и его "
                        "правила маршрутизации")
    if c["exit_inbound_id"] and not keep_exit:
        try:
            xui = await pool.get(panel)
            if any(i.get("id") == c["exit_inbound_id"] for i in await xui.inbounds()):
                await xui.delete_inbound(c["exit_inbound_id"])
            overview_cache.invalidate()
        except XUIError as exc:
            problems.append(f"служебный коннект на сервере выхода не удалён: {exc}")
    return problems


async def save(body: CascadeIn) -> dict:
    panel = db.get_panel(body.panel_id)
    if not panel:
        raise CascadeError("панель не найдена")
    if body.entry_node_id == body.exit_node_id:
        raise CascadeError("вход и выход должны быть на разных серверах")
    if reason := entry_reason(body.panel_id, body.entry_node_id):
        raise CascadeError(reason)
    async with _lock:
        old = next((c for c in db.list_cascades(body.panel_id) if c["entry_node_id"] == body.entry_node_id), None)
        if old and old["exit_node_id"] != body.exit_node_id and old["exit_inbound_id"]:
            try:
                xui = await pool.get(panel)
                await xui.delete_inbound(old["exit_inbound_id"])
            except XUIError as exc:
                log.warning("cascade %s: old exit connect not deleted: %s", old["id"], exc)
            db.update_cascade(old["id"], exit_inbound_id=0)
        c = db.save_cascade(body.panel_id, body.entry_node_id, body.exit_node_id, sorted(set(body.inbound_ids)),
                            body.ru_direct)
    overview_cache.invalidate()
    return await apply(c["id"])


async def remove(cascade_id: int) -> list[str]:
    async with _lock:
        c = db.get_cascade(cascade_id)
        if not c:
            return []
        problems = await _remove_parts(c)
        db.delete_cascade(cascade_id)
    overview_cache.invalidate()
    return problems


async def sync_all() -> None:
    for c in db.list_cascades():
        await apply(c["id"])


async def loop() -> None:
    while True:
        try:
            await sync_all()
        except Exception:  # noqa: BLE001 - the next round tries again
            log.exception("cascade sync failed")
        try:
            await asyncio.wait_for(_wake.wait(), SYNC_EVERY)
        except asyncio.TimeoutError:
            pass
        _wake.clear()


# ---------- view, check ----------

async def _host_ip(host: str) -> str:
    from . import probe

    return await probe._ip(host) if host else ""


async def view() -> dict[str, Any]:
    """The cascades with names and addresses, and for every v3 panel the servers that can be an entry or an exit."""
    panels = []
    cascades = []
    for panel in db.list_panels():
        try:
            xui = await pool.get(panel)
            await xui.ensure_ready()
            if not xui.is_v3:
                continue
            nodes = await xui.v3_nodes()
        except XUIError as exc:
            panels.append({"id": panel.id, "name": panel.name, "error": str(exc), "servers": []})
            nodes = None
        names = _names(panel, nodes or [])
        hosts = {0: urlsplit(panel.url).hostname or "", **{n.get("id"): n.get("address") or "" for n in nodes or []}}
        if nodes is not None:
            panels.append({"id": panel.id, "name": panel.name, "error": None, "servers": [
                {"node_id": node_id, "name": name, "entry_reason": entry_reason(panel.id, node_id)}
                for node_id, name in names.items()]})
        for c in db.list_cascades(panel.id):
            entry_ip, exit_ip = await asyncio.gather(_host_ip(hosts.get(c["entry_node_id"], "")),
                                                     _host_ip(hosts.get(c["exit_node_id"], "")))
            port = await _exit_port(panel, c)
            cascades.append({
                **c, "panel_name": panel.name,
                "entry_name": names.get(c["entry_node_id"], f"узел #{c['entry_node_id']}"),
                "exit_name": names.get(c["exit_node_id"], f"узел #{c['exit_node_id']}"),
                "entry_ip": entry_ip, "exit_ip": exit_ip, "exit_port": port,
                "firewall": _firewall(entry_ip, port) if entry_ip and port else []})
    return {"panels": panels, "cascades": cascades}


async def _exit_port(panel: db.Panel, c: dict) -> int:
    if not c["exit_inbound_id"]:
        return 0
    try:
        xui = await pool.get(panel)
        inbound = next((i for i in await xui.inbounds() if i.get("id") == c["exit_inbound_id"]), None)
    except XUIError:
        return 0
    return int(inbound.get("port") or 0) if inbound else 0


def _firewall(entry_ip: str, port: int) -> list[str]:
    """For the exit server, to run by hand (the admin keeps no SSH access): its service port answers the entry
    alone. With ufw off they are not needed for the cascade to work, only to hide the port."""
    return [f"ufw insert 1 allow proto tcp from {entry_ip} to any port {port}",
            f"ufw insert 2 deny proto tcp from any to any port {port}"]


async def check(cascade_id: int) -> dict[str, Any]:
    """Go out through one of the cascade's connects, the way a client does, and ask which address the internet sees."""
    from . import probe

    c = db.get_cascade(cascade_id)
    if not c:
        raise CascadeError("каскад удалён")
    panel = db.get_panel(c["panel_id"])
    if not panel:
        raise CascadeError("панель удалена из админки")
    try:
        xui = await pool.get(panel)
        inbounds = await xui.inbounds()
        urls = await xui.v3_client_links(probe.PROBE_EMAIL)
    except XUIError as exc:
        raise CascadeError(str(exc)) from exc
    link = remark = None
    for url in urls:
        try:
            candidate = parse(url)
        except LinkError:
            continue
        inbound = probe._match(candidate, inbounds)
        if inbound and inbound.get("id") in c["inbound_ids"] and inbound.get("enable", True):
            link, remark = candidate, inbound.get("remark") or f"#{inbound.get('id')}"
            break
    if not link:
        raise CascadeError("у служебного клиента проверки ещё нет ссылки на коннекты каскада: дождитесь проверки "
                           "коннектов (раз в несколько минут)")
    xray = probe.Xray([link])
    error = await xray.start()
    try:
        if error:
            raise CascadeError(f"Xray не запустился: {error}")
        async with httpx.AsyncClient(proxy=f"http://127.0.0.1:{xray.ports[0]}", timeout=CHECK_TIMEOUT) as http:
            failures = []
            for url in IP_URLS:
                try:
                    resp = await http.get(url)
                    ip = resp.text.strip()
                    if resp.status_code == 200 and ip:
                        return {"ok": True, "ip": ip, "via": remark, "service": url}
                    failures.append(f"{url}: HTTP {resp.status_code}")
                except httpx.HTTPError as exc:
                    failures.append(describe(exc))
            reason = xray.reason(0)
            return {"ok": False, "via": remark, "error": reason or "; ".join(failures)}
    finally:
        await xray.stop()
