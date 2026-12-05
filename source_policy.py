"""Per-session source selection and health denominator policy."""
from __future__ import annotations
import json, os
from atomic_io import atomic_text_write
from pathlib import Path
BASE=Path(__file__).resolve().parent
DEFAULTS={
    "authenticated":{"enabled":"auto","required":True},
    "anonymous":{"enabled":True,"required":True},
    "direct":{"enabled":True,"required":False},
    "piratetok_js":{"enabled":False,"required":False},
    "node_connector":{"enabled":False,"required":False},
    "node_connector_auth":{"enabled":False,"required":False},
    "browser_dom":{"enabled":False,"required":False},
    "tikfinity":{"enabled":False,"required":False},
}
def config_path(): return (Path(os.environ.get("TLC_RUNTIME_ROOT","") or BASE/"_runtime_state")/"source_policy.json")
def load(auth_enabled):
    p=config_path(); p.parent.mkdir(parents=True,exist_ok=True)
    if not p.exists(): atomic_text_write(p,json.dumps({"schema_version":7,"sources":DEFAULTS},ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    try: cfg=json.loads(p.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as exc:
        raise ValueError(f'无法读取线路配置 {p.name}，原配置已保留') from exc
    rows=cfg.get("sources") if isinstance(cfg,dict) and isinstance(cfg.get("sources"),dict) else {}
    schema = int(cfg.get("schema_version", 0) or 0) if isinstance(cfg, dict) else 0
    if schema < 2 and isinstance(rows.get("direct"), dict) and rows["direct"].get("required") is True:
        rows = {**rows, "direct": {**rows["direct"], "required": False}}
    # v3.17.1 keeps historical observers available, but Browser DOM is a known-dead
    # route in this deployment and must not auto-launch Edge. Schema 6 forces it
    # off for policies created by v3.15.0; it can still be manually re-enabled.
    if schema < 7:
        normalized = {name: {**fallback, **rows.get(name, {})} for name, fallback in DEFAULTS.items()
                      if isinstance(rows.get(name, {}), dict)}
        for name in ('node_connector', 'node_connector_auth', 'piratetok_js', 'tikfinity'):
            normalized[name] = {**DEFAULTS[name], 'enabled': False}
        if schema < 6:
            normalized['browser_dom'] = dict(DEFAULTS['browser_dom'])
        # Keep the complete prior configuration for manual comparison or rollback.
        if p.exists():
            backup = p.with_suffix('.pre-v7.json')
            if not backup.exists():
                atomic_text_write(backup, p.read_text(encoding='utf-8-sig'))
        rows = normalized
        atomic_text_write(p, json.dumps({'schema_version': 7, 'sources': rows}, indent=2))
    out={}
    for name,fallback in DEFAULTS.items():
        row={**fallback,**(rows.get(name) if isinstance(rows.get(name),dict) else {})}; enabled=row.get("enabled",True)
        if name in {"authenticated","node_connector_auth"}:
            selected=bool(auth_enabled) if str(enabled).lower()=="auto" else bool(enabled and auth_enabled)
            reason="" if selected else "Disabled by configuration (monitor account not signed in)"
        elif str(enabled).lower()=="auto":
            selected=True; reason=""
        else:
            selected=bool(enabled); reason="" if selected else "Disabled by configuration"
        required=bool(row.get("required")) and selected; out[name]={"selected":selected,"required":required,"optional":not required,"disabled_reason":reason}
    return out
def expected_sources(policy): return [k for k,v in policy.items() if v.get("selected") and v.get("required")]


OPTIONAL = ('node_connector','node_connector_auth','piratetok_js','tikfinity','browser_dom')


def optional_settings():
    policy = load(True)
    return {name: policy[name]['selected'] for name in OPTIONAL}


def save_optional(values):
    if not isinstance(values, dict) or set(values) != set(OPTIONAL) or any(type(v) is not bool for v in values.values()):
        raise ValueError('Invalid optional source settings')
    load(True)
    path = config_path()
    cfg = json.loads(path.read_text(encoding='utf-8-sig'))
    for name in OPTIONAL:
        cfg['sources'].setdefault(name, dict(DEFAULTS[name]))['enabled'] = values[name]
    atomic_text_write(path, json.dumps(cfg, ensure_ascii=False, indent=2))
    return dict(values)
