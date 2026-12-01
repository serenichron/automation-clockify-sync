"""Classify entry descriptions using the existing work taxonomy."""

import re

SUB = {
    "1.1": "Suport și inbox",
    "1.2": "Comenzi și plăți",
    "1.3": "Programare servicii",
    "1.4": "Rapoarte recurente",
    "2.1": "Actualizări și QA de regresie",
    "2.2": "Bug-uri raportate",
    "2.3": "Securitate, backup, monitorizare",
    "2.4": "Infrastructură și hosting",
    "2.5": "Igiena codului și teste automate",
    "3.1": "Campanii promo",
    "3.2": "Newsletter (Insider)",
    "3.3": "Automatizări de email",
    "3.4": "Opt-in-uri și pagini de captare",
    "3.5": "Reclame și măsurare",
    "3.6": "Recenzii și social",
    "4.1": "Producție și încărcare de teste",
    "4.2": "Editări pe conținut existent",
    "4.3": "Traduceri",
    "4.4": "Audio și imagini",
    "5.1": "Experiență de utilizare și design",
    "5.2": "Viteză și performanță",
    "5.3": "Fluxuri interne și automatizări",
    "6.1": "Funcționalități noi",
    "6.2": "Cercetare și experimente",
    "6.3": "Integrări și migrări de platformă",
    "7.1": "Ședințe cu clientul",
    "7.2": "Project management",
    "7.3": "Planificare, estimări, scoping",
    "0": "Neclar",
}
CAT = {
    "1": "Operațiuni curente",
    "2": "Mentenanță și fiabilitate",
    "3": "Marketing și vânzări",
    "4": "Conținut și produs educațional",
    "5": "Îmbunătățiri",
    "6": "Dezvoltare nouă",
    "7": "Coordonare și management",
    "0": "Neclar",
}
OPS = "Operațiuni lunare"
CAMP = "Campanii și email"
ES = "Emblem Studio și opt-in-uri"
TR = "Traduceri"
SB = "Conținut ScoreBuilder și activități"
T16 = "Teste 16–18"
BULK = "Încărcare în masă (bulk import)"
ADV = "Tipuri avansate de întrebări"
AI = "AI Writing și Speaking"
CRED = "Credite"
DASH = "Dashboard și Content Library"
NET = "Netcup"
BUG = "Bug-uri și timere"
SH = "Speaker Habit și Speech Lab"
ADS = "Reclame și măsurare"
PLAT = "Mentenanță platformă"
PERF = "Performanță"
PRAC = "Funcții noi de exersare"
CHK = "Checkout și plăți"
SEC = "Securitate și confidențialitate"
GEN = "Coordonare generală"
UNK = "Neatribuit"
INSUF = "descriere insuficientă"
INT = "posibil intern, de verificat"
MIX = "mai multe subiecte într-o intrare"
# (regex, subcat, initiative, rhythm or None, flag or None)
R = [
    (
        r"caveat: the messages below|finetune|codex|claude session|session transcripts|syncthing|project[- ]move|omarchy|multica issue creation skill|fable 5 goal|macbook task record|port 5900|folder consolidation|session inventory across three machines|chrome launch failure|recovery session reattached",
        "0",
        UNK,
        None,
        INT,
    ),
    (r"^pm (june|aug|sep|oct)", "7.2", GEN, "recurent", None),
    (
        r"weekly check-?in|check-in with (?:the )?client|met with (?:the )?client|quick check-in|weekly delivery and support|impromptu google meet",
        "7.1",
        GEN,
        "recurent",
        None,
    ),
    (
        r"team-wide call|project-management check-in|tstprep pm$",
        "7.2",
        GEN,
        "recurent",
        None,
    ),
    (r"payment report", "1.4", OPS, "recurent", None),
    (r"team coordination", "7.2", GEN, "recurent", None),
    (r"^investigate bug|^debugg\w* (issues|user)", "2.2", BUG, "reactiv", None),
    (r"upload \+ qa pass on prod - social", "4.1", SB, "proiect", None),
    (r"tp - weekly reports|tp - monthly report", "1.4", OPS, "recurent", None),
    (r"inboxing", "1.1", OPS, "recurent", None),
    (r"customer support report", "1.1", OPS, "reactiv", None),
    (
        r"order check|bump_purchase|contact details of a client|tec vouchers",
        "1.2",
        OPS,
        "recurent",
        None,
    ),
    (r"502|php-fpm|crash", "2.2", BUG, "reactiv", None),
    (
        r"ttfb|flyingpress|pagespeed|quiz-dashboard loading|code optimizations",
        "5.2",
        PERF,
        "proiect",
        None,
    ),
    (
        r"speaker habit|speech|elsa|pronunciation|speaking app|ai lab|toefl proposal|toefl submissions|submissions export|submission archives|prototype|usability|manuscript upload",
        "6.2",
        SH,
        "proiect",
        None,
    ),
    (r"coaching calls automation", "5.3", OPS, "proiect", None),
    (
        r"coaching calls registration|coaching calls session",
        "2.2",
        BUG,
        "reactiv",
        None,
    ),
    (
        r"set-up coaching|follow-up coaching|trigger bulk action|set-up group classes|set-up webinars|add webinars|update group classes|check assets for group classes",
        "1.3",
        OPS,
        "recurent",
        None,
    ),
    (r"sotellus", "3.6", OPS, "recurent", None),
    (
        r"tp - insider|emails for insider|templates for insider",
        "3.2",
        CAMP,
        "recurent",
        None,
    ),
    (r"tp - promo$", "3.1", CAMP, "recurent", INSUF),
    (
        r"design new email template|test new email templates|new email design|html component for testimonials|email-template components|email templates - tst",
        "5.1",
        CAMP,
        "proiect",
        None,
    ),
    (
        r"automation for private lessons|upgrade automation|upsell automation|auto-?responder|submission history email|susmission history email|group classes automation|classes/lesson automation|speaking questions email journeys",
        "3.3",
        CAMP,
        "proiect",
        None,
    ),
    (
        r"peak performance|hal+oween|promo|sale campaign|sales campaign|campaign|flash sale|anniversary|student.?s? day|black friday|coupon|slide-in|referral image|canva|testimonial|facebook page|portfolio description|social media|voice-corpus|banner|approval doc|september plan|educator",
        "3.1",
        CAMP,
        "proiect",
        None,
    ),
    (
        r"translation renderer|system for translating|language-switcher",
        "6.1",
        TR,
        "proiect",
        None,
    ),
    (
        r"translat|hreflang|es-419|localized|portuguese|taxonomy rule|english[- ]source|english homepage|homepage update|homepage source|page-title fields|yoast title|correction[- ]tool|draft-correction|elementor rendering|sidebar layout|production content for review|five-source hybrid export|source fingerprints",
        "4.3",
        TR,
        "proiect",
        None,
    ),
    (
        r"set up emblem studio|emblem studio integration|emblem studio lite|es plugin|lite update|lite dependency",
        "6.3",
        ES,
        "proiect",
        None,
    ),
    (
        r"opt-?ins?\b|optins?\b|exit intent|sign[- ]?up form|sing-up form|thrive leads|lead magnet|freebie|ninja forms|es embed|thank you state|emblem|es version|es assets",
        "3.4",
        ES,
        "proiect",
        None,
    ),
    (
        r"netcup|tailscale|tailnet|dress rehearsal|digitalocean|migration|dump and transfer|uploads synchronization|copy guard|candidate hostname",
        "2.4",
        NET,
        "proiect",
        None,
    ),
    (r"ai credits|credits system", "6.1", CRED, "proiect", None),
    (
        r"question snapshots|ai plugin|ai partial disabling|migrate ai calls|ai feedback|ai in test mode|test[- ]mode|inference|openai|azure|student-response export|rebuild of tst ai",
        "6.1",
        AI,
        "proiect",
        None,
    ),
    (r"llm-discovery", "6.2", UNK, "proiect", None),
    (r"ai model|models checker|model test|gpt5|modele tst", "6.2", AI, "proiect", None),
    (r"qa pass.*netcup", "2.4", NET, "proiect", None),
    (
        r"process documents for quiz upload|upload test 16|tests 16-18|test 18",
        "4.1",
        T16,
        "proiect",
        None,
    ),
    (r"audio files generation|audio generation", "4.4", T16, "proiect", None),
    (
        r"bulk upload script|bulk content uploader|bulk import integration|bulk feature",
        "5.3",
        BULK,
        "proiect",
        None,
    ),
    (
        r"bulk import|bulk script|quiz and question id|quiz reupload|reassociate quizzes|modus column|upload sheet",
        "4.1",
        BULK,
        "proiect",
        None,
    ),
    (
        r"doc extraction|listen and repeat extraction|listening transcripts|transcript for listening|process and import sb|social media materials|extract links from sb",
        "4.1",
        SB,
        "proiect",
        None,
    ),
    (
        r"build a sentence with feedback|listen and repeat|listen to a conversation|quiz type for reading sb|tracking document|tracking sheet|scorebuilder|client feedback on content|documentation for new exercises|practice activities|practice pack",
        "4.2",
        SB,
        "proiect",
        None,
    ),
    (r"misc content edits", "4.2", "Conținut cursuri și teste (editări)", None, INSUF),
    (r"course update|asset updates|insert page updates", "4.2", UNK, None, INSUF),
    (r"edit free resources page|free practices page", "4.2", UNK, "proiect", None),
    (
        r"new structure for advanced question types|svelte|advanced quizzes$",
        "6.1",
        ADV,
        "proiect",
        None,
    ),
    (r"implement new quiz timers", "5.1", PRAC, "proiect", None),
    (
        r"implement quiz reset|submission favorite|submission retry|delete submission|new audio upload|question versioning|submission history",
        "6.1",
        PRAC,
        "proiect",
        None,
    ),
    (
        r"dashboard overview|mobile dashboard|new dashboard|connect new dashboard|call with .* - dashboard|dashboard pages",
        "6.1",
        DASH,
        "proiect",
        None,
    ),
    (r"content library|site dashboard dependency", "5.1", DASH, "proiect", None),
    (
        r"cleanup old code|automated tests|ci setup|continuous integration|test harness|regression test|integration fixture",
        "2.5",
        PLAT,
        "proiect",
        None,
    ),
    (
        r"request monitoring|admin logs|issue monitor|email logging",
        "2.3",
        PLAT,
        "proiect",
        None,
    ),
    (
        r"acme|tls certificate|firewall|403 gate|flood|media[- ]bucket|wasabi|security|hardening|consent|privacy|gpc|dsar|retention|credential|backup",
        "2.3",
        SEC,
        "proiect",
        None,
    ),
    (
        r"google ads|\bads\b|ga4|gtm|merchant|conversion|purchase[- ]tracking|analytics|search console|clarity|advertising|media-plan|search campaign|split tests|event merging|segment|win-back|resource tags|registration workflows|tracking readiness|automatic offers",
        "3.5",
        ADS,
        "proiect",
        None,
    ),
    (
        r"checkout|stripe|one-time payment|woocommerce|subscription|repurchase|eligibility|upsell|tec purchasers|course access",
        "5.1",
        CHK,
        "proiect",
        None,
    ),
    (r"qa pass|regression pass|qa testing|qa report", "2.1", PLAT, "recurent", None),
    (
        r"investigate bug|bugfix|\bbugs?\b|debugg|user tickets|user reported|timers?\b|missing practice|loading|502|crash|safari|seo$",
        "2.2",
        BUG,
        "reactiv",
        None,
    ),
    (
        r"deploy|release|qa branch|qa→production|composer|satispress|plugin|learndash advance quizzes|staging|trellis|redis|worktree|dependenc|ssh|tunnel|production access|remote",
        "2.1",
        PLAT,
        "recurent",
        None,
    ),
    (r"misc communication and admin", "7.2", GEN, "recurent", INSUF),
    (
        r"^pm$|pm with|- pm$|status check|team coordination|general task updates|tech meeting|coordinate|work session|discovery call|issues? .*assigned|created .*issue|multica|task progress|workstream goal",
        "7.2",
        GEN,
        "recurent",
        None,
    ),
    (r"full tst inventory", "7.3", UNK, "proiect", INSUF),
    (r"statement of work|requirements spec|scope of work", "7.3", AI, "proiect", None),
]
R = [(re.compile(a), b, c, d, e) for a, b, c, d, e in R]
DEF_R = {"1": "recurent", "7": "recurent"}


def mode(d):
    if re.search(
        r"\b(call|meeting|check-?in|attended|held|met with|pm with|discuss(ed|ing)?|work session|onboarding|assist|coordinat\w*)\b|^with ",
        d,
    ):
        return "colaborare"
    if re.search(
        r"\bqa\b|review|verif|regression pass|audit|validated|inspected|\btest(ed|ing)\b",
        d,
    ):
        return "verificare"
    if re.search(
        r"\bplan|scop|brief|spec\b|requirements|proposal|cost model|estimate", d
    ):
        return "planificare"
    return "execuție"


def classify(desc):
    d = re.sub(r"\s+", " ", desc.lower())
    d = re.sub(r"^(tstp|tst prep level [12]|tst prep|tst)\s*[—-]\s*", "", d)
    for rx, sub, ini, rh, fl in R:
        if rx.search(d):
            if rh is None:
                rh = DEF_R.get(sub[0], "proiect") if sub != "0" else ""
            if sub == "2.2" or re.search(
                r"emergency|mitigated|incident|crash|502|flood", d
            ):
                rh = "reactiv"
            fl2 = [fl] if fl else []
            if (
                len(d.split()) <= 3
                and INSUF not in fl2
                and sub not in ("1.1", "1.2", "1.3", "1.4", "3.2", "7.1")
                and not re.match(r"pm (june|aug|sep)", d)
            ):
                fl2.append(INSUF)

            if d.count(",") >= 2 or d.count(";") >= 1:
                fl2.append(MIX)
            return sub, ini, mode(d), rh, fl2
    return "0", UNK, mode(d), "", [INSUF] if len(d.split()) <= 4 else []
