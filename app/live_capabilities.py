"""On-demand observation of installed tools and their local prerequisites."""
from __future__ import annotations
import re
from types import SimpleNamespace

from app import access_control
from app.service_status import snapshot
from core.provider_settings import get_active_provider, get_provider_api_key

DOMAINS = {
    "Forex": ("forex_report",),
    "Gmail": ("email_gmail",),
    "Calendar": ("calendar_google",),
    "Reminders": ("reminder", "schedule_reminder", "schedule_automated_task"),
    "Planning": ("personal_planner","personal_plan"),
    "Files": ("file_controller","file_processor"),
    "Browser": ("browser_control","web_search"),
    "Computer": ("computer_control","open_app","computer_settings"),
    "Development": ("dev_agent","code_helper"),
    "Music": ("spotify_control","youtube_video"),
    "Memory": ("memory_search","remember_intention","search_memory"),
    "Agents": ("agent_manager",),
}


def owner():
    return access_control.current_role()=="MASTER" or access_control.is_verified_telegram_owner()


def intent(text):
    t=" ".join(text.casefold().strip(" ?.!\n").split())
    if len(t)>140:
        return None
    if re.fullmatch(r"(?:friday[ ,]+)?(?:what can you do(?: now| for me)?|(?:show |list )?(?:your )?(?:skills|capabilities)|(?:oyata |oya |dan |dn |den |danta )*(?:monawada|monwada|mokakda|mona wada)(?: (?:karanna|karan[a]?|puluwan|puluwanda|puluwn|pulu wanda|wada|dewal|tiyenne|dan|da|mata|kiyanna|oyata))+|(?:ඔයාට |දැන් |මට )*(?:මොනවද|මොනවාද|මොන වැඩද|කරන්න පුළුවන් මොනවද)(?: කරන්න| පුළුවන්| පුලුවන්| දැන්| කියන්න| ඔයාට)*)", t):
        return "skills"
    if re.fullmatch(r"(?:friday[ ,]+)?(?:system status|service status|check services|what is connected|what's connected|(?:system|services|agentla|system eka|okkoma) (?:wada(?:da| neda)?|hari(?:da)?|status eka)|සේවා තත්ත්වය|පද්ධතිය වැඩද|ඔක්කොම වැඩද)",t):
        return "status"
    if re.fullmatch(r"(?:friday[ ,]+)?(?:is |check |mage |මගේ )?(?:gmail|calendar|telegram|mt5|forex|scheduler|gemini|ai|backup)(?: eka| එක)? (?:status|connected|working|wada|wadada|wada neda|connect welada|වැඩද|සම්බන්ධද)",t):
        return "service"
    return None


def inspect(agent):
    names=sorted({d.name for d in agent._tool_declarations()})
    data={"tools":names, "skills":[name for name,tools in DOMAINS.items() if set(tools).intersection(names)]}
    if not owner():
        return data
    state=getattr(agent,"_runtime_state",None) or SimpleNamespace()
    services=snapshot(state)
    provider=get_active_provider()
    services["Gemini"]="configured" if getattr(agent,"client",None) is not None else "unconfigured"
    if provider=="gemini":
        services["AI"]=services["Gemini"]
    else:
        services["AI"]="configured" if get_provider_api_key(provider) else "unconfigured"
    data["provider"]=provider
    if "Gmail" in data["skills"] or "Calendar" in data["skills"]:
        from plugins import _google_core
        google=("unconfigured" if not _google_core.is_configured() else
                "token present" if _google_core.is_authorized() else "sign-in required")
        for service in ("Gmail","Calendar"):
            if service in data["skills"]:
                services[service]=google
    backup=getattr(state,"backup_manager",None)
    if backup is not None:
        try:
            b=backup.get_diagnostics()
            services["Backup"]=("disabled" if not b["enabled"] else "blocked" if b["uploads_blocked"]
                                else "configured" if b["restore_verified"] else "unknown")
        except (KeyError,ValueError,TypeError,RuntimeError,OSError):
            services["Backup"]="unknown"
    data["services"]=services
    return data


def lookup(agent, text):
    topic = intent(text)
    if not topic:
        return None
    try:
        info = inspect(agent)
    except (AttributeError,ValueError,TypeError,OSError,RuntimeError):
        return {"topic":topic, "unavailable":True}
    info["topic"]=topic
    if topic=="service":
        requested=text.casefold().split()
        info["services"]={name:value for name,value in info.get("services",{}).items()
                          if name.lower().split()[0] in requested}
    return info


def tool_outcome(result):
    """A tool returning text alone is not proof of a completed action."""
    if result is None or not str(result).strip():
        return "unverified"
    t=str(result).strip().casefold()
    if re.search(r"\b(?:failed|error|denied|blocked|unavailable|unauthorized|unverified|crashed|not available|not configured|not permitted|not authorized|cannot|could not)\b|අසාර්ථක|තහවුරු නැහැ|කරන්න බැහැ",t):
        return "failed"
    if re.search(r"\b(?:pending|waiting for|queued|confirm|awaiting|approval required)\b|තහවුරු කරන්න",t):
        return "pending"
    if re.match(r"^(?:successfully |sent\b|completed\b|saved\b|created\b|scheduled\b)",t):
        return "reported success"
    return "returned data"


def for_prompt(agent):
    if not owner():
        return ""
    try:
        info=inspect(agent)
    except (AttributeError,ValueError,TypeError,OSError,RuntimeError):
        return "\nRuntime services unverified."
    return ("\nLocal status at start of turn only. Running means worker only. Configured or token present "
            "does not prove remote access. Fresh refers to a snapshot, not execution. Use permitted tools for current facts. "
            + str(info["services"]) + ". Selected text provider: "+info["provider"]+".")
