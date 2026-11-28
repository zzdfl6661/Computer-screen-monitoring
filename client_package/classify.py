"""
学习/娱乐活动分类（置信度感知融合 + 分层信号）

信号来源（端侧，截图不出本机）：
  1. process  前台窗口所属进程名匹配（仅看前台；浏览器与 java 视为中性，交给标题判定）
  2. title    窗口标题 + 站点声誉（站点名/域名）语义判级
  3. text_llm 本地文本 LLM 判级（可选，pluggable，离线降级到规则）
  4. efficientnet_probe 本地 EfficientNet-B0 影子探针（默认关，只记录 ImageNet Top-K，
     没有 game/non-game 头，因此不参与最终判定）
  5. server_vlm 服务端视觉兜底（enable_server_vision：仅对“不确定”样本上传降采样截图，
     由服务端 OCR+规则判级）

融合：每个信号贡献 = 权重 × 自身置信度；总证据归一化后 argmax + 置信度阈值。
低置信 → 标记不确定 → 触发服务端视觉兜底；只有没有前台窗口或桌面外壳才返回 idle。
"""
import os
import platform
import re
import logging
import time

# 健壮性：相对/绝对导入兜底，capture / psutil 延迟导入，
# 使本模块在没有 pyautogui / cv2 / psutil 时也能被评测脚本导入。
try:
    from .config import ConfigManager
except Exception:
    from config import ConfigManager

try:
    from logger import setup_logger
except Exception:
    def setup_logger(name):
        return logging.getLogger(name)

logger = setup_logger('classify')
config_manager = ConfigManager()


# ---------------------------------------------------------------------------
# 静态配置（可被 config.json 覆盖）
# ---------------------------------------------------------------------------
DEFAULT_SITE_REPUTATION = {
    "study": [
        "leetcode", "力扣", "coursera", "edx", "khan", "khanacademy", "codecademy",
        "udacity", "mooc", "中国大学mooc", "腾讯课堂", "网易云课堂", "学堂在线",
        "juejin", "csdn", "stackoverflow", "stack overflow", "github", "gitlab", "arxiv",
        "researchgate", "wikipedia", "wiki", "wolfram", "geogebra", "desmos",
        "docs", "notion", "腾讯会议", "钉钉", "学习通", "雨课堂", "百度文库",
        "道客巴巴", "知乎", "掘金", "博客园", "可汗",
        "scratch", "ted", "学而思", "作业帮", "有道", "沪江", "猿辅导", "洋葱学园",
    ],
    "entertainment": [
        "netflix", "hulu", "disney", "hbo", "twitch", "tiktok", "douyin",
        "抖音", "kuaishou", "快手", "weibo", "微博", "instagram", "facebook",
        "twitter", "snapchat", "spotify", "apple music", "netease cloud music",
        "网易云音乐", "qq音乐", "酷狗", "酷我", "steam", "epic",
        "uplay", "battlenet", "weixin", "wechat", "王者荣耀", "英雄联盟",
        "原神", "和平精英", "pubg", "fortnite", "steamcommunity",
        "xiaohongshu", "小红书", "tieba", "贴吧",
        "4399", "7k7k", "洛克王国", "赛尔号", "蛋仔派对", "球球大作战",
        "米游社", "hoyoverse", "米哈游",
    ],
    "ambiguous": [
        "youtube", "bilibili", "哔哩哔哩", "b站", "iqiyi", "爱奇艺", "优酷",
        "腾讯视频", "芒果tv", "taobao", "淘宝", "jd", "京东", "baidu", "百度",
        "sogou", "搜狗",
    ],
}

DEFAULT_WEIGHTS = {
    "process": 0.45,
    "title": 0.30,
    "text_llm": 0.20,
}
DEFAULT_CONF_THRESHOLD = 0.45


def _cfg(key, default):
    val = config_manager.get(key)
    return val if val is not None else default


SITE_REPUTATION = _cfg('site_reputation', DEFAULT_SITE_REPUTATION)
WEIGHTS = _cfg('fusion_weights', DEFAULT_WEIGHTS)
CONF_THRESHOLD = float(_cfg('confidence_threshold', DEFAULT_CONF_THRESHOLD))
# “不确定”判定阈值（可配置）：赢家归一化分数低于下限、或与前一名差距过小 → uncertain
FUSION_MIN_CONF = float(_cfg('fusion_min_confidence', 0.40))
FUSION_MARGIN = float(_cfg('fusion_margin', 0.05))
AMBIGUOUS_SITE_TOKENS = set(SITE_REPUTATION.get('ambiguous', []))


# 浏览器进程（中性，交给标题/站点判定）
BROWSER_HINTS = [
    'chrome', 'chromium', 'firefox', 'edge', 'safari', 'opera', 'brave',
    'vivaldi', 'maxthon', '360se', '360浏览器', 'qqbrowser', 'qq浏览器',
    'sogou explorer', '搜狗浏览器', 'liebao', '猎豹浏览器', 'iexplore',
]
# 进程名含糊：java/javaw 既可能是编程 IDE，也可能是 Minecraft；
# origin 同名冲突（OriginLab 绘图 vs EA 游戏平台），交给标题判定
AMBIGUOUS_PROCESS_HINTS = ['java', 'javaw', 'origin']

# 桌面外壳/系统界面进程：前台是它们且无标题 → 真正空闲（桌面、锁屏、搜索、开始菜单）
DESKTOP_SHELL_PROCESSES = [
    'explorer.exe', 'dwm.exe', 'searchui.exe', 'searchapp.exe',
    'applicationframehost.exe', 'lockapp.exe', 'startmenuexperiencehost.exe',
    'shellexperiencehost.exe', 'shellhost.exe', 'textinputhost.exe',
    'systemsettings.exe', 'ms-settings',
    'windowsinternal.composableshell.experiences.shellframehost.exe',
]

SYSTEM_PROCESSES = [
    "system", "system idle process", "registry", "smss.exe", "csrss.exe",
    "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe", "lsm.exe",
    "svchost.exe", "explorer.exe", "taskhost.exe", "dwm.exe", "conhost.exe",
    "rundll32.exe", "dllhost.exe", "ctfmon.exe", "audiodg.exe", "wmpnetwk.exe",
    "spoolsv.exe", "schedsvc.exe", "msmpeng.exe", "searchindexer.exe",
    "wmiapsrv.exe", "unsecapp.exe", "wmiadap.exe", "wmiprvse.exe",
    "taskmgr.exe", "cmd.exe", "powershell.exe", "trae-sandbox.exe",
]

# 娱乐进程（已移除浏览器与 java，避免“浏览器一律娱乐”的致命误判）
ENTERTAINMENT_PROCESSES = [
    "steam", "steamwebhelper", "steamservice", "epicgameslauncher", "epicwebhelper",
    "origin", "ea desktop", "uplay", "ubisoft connect", "battle.net", "battlenet",
    "gog galaxy", "itch", "minecraft launcher", "tlauncher",
    "game", "games", "gaming", "valorant", "valorant-win64-shipping",
    "league of legends", "lol", "leagueclient", "riot client", "riot client ux",
    "riotclientservices", "riotclientux",
    "dota", "dota2", "steamapps", "csgo", "csgo64", "csgo_launcher",
    "minecraft", "minecraftserver", "fortnite", "fortniteclient-win64-shipping",
    "pubg", "pubg lite", "apex", "apex legends", "apexlauncher",
    "overwatch", "overwatch.exe", "world of warcraft", "wow", "wow64",
    "fifa", "fifa20", "fifa21", "fifa22", "fifa23", "fifa24",
    "nba", "nfl", "mlb", "rocket league", "rocketleague",
    "roblox", "robloxplayer", "robloxplayerbeta", "among us", "amongus",
    "genshin impact", "genshinimpact", "yuanshen", "honkai impact",
    "honkai impact 3rd", "honkai", "honkai3rd", "崩坏3", "原神",
    "王者荣耀", "honor of kings", "英雄联盟", "leagueclientux",
    "绝地求生", "pubg mobile", "和平精英", "crossfire", "穿越火线",
    "dnf", "地下城与勇士", "梦幻西游", "问道", "剑网3", "jx3",
    "天涯明月刀", "逆水寒", "第五人格", "identity v",
    "bilibili", "bilibili client", "bilibili pc", "bilibili app",
    "youtube music", "youtube gaming", "youtube desktop",
    "netflix app", "hulu", "disney+", "disneyplus",
    "hbo max", "hbomax", "twitch", "twitch studio",
    "spotify", "spotify.exe", "apple music", "itunes",
    "netease cloud music", "cloudmusic", "网易云音乐", "qqmusic", "qq音乐",
    "kugou", "酷狗音乐", "kuwo", "酷我音乐", "qianqian", "千千音乐",
    "xiami", "虾米音乐", "vlc", "vlc.exe", "wmplayer", "windows media player",
    "potplayer", "potplayermini", "potplayermini64", "gom player", "kmplayer",
    "mpc-hc", "mpc-be",
    "weixin", "wechat", "wechatweb", "qq", "qq.exe", "qqmusic",
    "weibo", "weibo.exe", "微博", "twitter", "facebook", "instagram",
    "tiktok", "douyin", "抖音", "kuaishou", "快手",
    "xhs", "小红书", "zhihu", "知乎", "tieba", "贴吧",
    "snapchat", "telegram", "discord", "slack",
    "skype", "line", "kakaotalk", "whatsapp", "viber",
    "emulator", "模拟器", "nox", "noxplayer", "bluestacks", "蓝叠",
    "memu", "ldplayer", "雷电模拟器", "tencent gaming buddy", "gameloop",
]

STUDY_PROCESSES = [
    "word", "winword", "excel", "powerpoint", "powerpnt", "outlook", "onenote",
    "notepad", "notepad++", "sublime", "sublime text", "vscode", "code",
    "workbuddy", "codebuddy", "trae", "chatgpt", "codex", "openai", "claude",
    "claudecode", "cursor", "windsurf", "copilot", "codeium", "github desktop",
    "pycharm", "idea", "intellij", "eclipse", "netbeans", "visual studio",
    "devenv", "studio64", "android studio",
    "adobe reader", "acrobat", "pdf", "pdf reader", "foxit reader",
    "zotero", "endnote", "mendeley", "citavi", "jabref",
    "matlab", "mathematica", "maple", "spss", "sas", "stata",
    "originpro", "graphpad", "sigmaplot", "chemdraw",
    "autocad", "solidworks", "catia", "ansys", "abaqus",
    # 终端/容器/开发工具：前台终端是生产力活动；后台进程仍不会参与判定
    "powershell", "pwsh", "windowsterminal", "windows terminal", "wt", "cmd", "conhost",
    "terminal", "wsl", "docker desktop", "dockerdesktop",
    # 视频会议/网课工具（青少年场景下 Zoom/Teams 基本是上网课，不再判娱乐）
    "zoom", "teams", "ms-teams", "msteams", "wemeetapp", "腾讯会议", "钉钉",
]


def _match_token(text, token):
    """边界感知匹配：ascii 令牌用 \\b 边界（允许末尾数字，避免 'idea' 漏配 'idea64'，
    但阻止 'code' 命中 'vscode'/'decode'、'lib' 命中 'bilibili'）；中文退化为子串。"""
    if token.isascii():
        return bool(re.search(r'(?<![a-z0-9])' + re.escape(token) + r'(?![a-z])', text))
    return token in text


# ---------------------------------------------------------------------------
# 学科细分（subject）：判为 study 后再按学科关键词打分，供看板统计学习内容构成。
# 词表与服务端 app/vision.py 保持一致；config.json 的 subject_keywords 可整表覆盖。
# ---------------------------------------------------------------------------
DEFAULT_SUBJECT_KEYWORDS = {
    "math": [
        "数学", "函数", "方程", "几何", "代数", "微积分", "导数", "三角函数",
        "正弦", "余弦", "正切", "概率", "统计", "数列", "向量", "不等式",
        "因式分解", "二次函数", "圆锥曲线", "立体几何", "线性代数", "高等数学", "奥数",
        "math", "mathematics", "algebra", "geometry", "calculus", "trigonometry",
        "arithmetic", "equation", "probability", "wolfram", "geogebra", "desmos",
    ],
    "programming": [
        "编程", "代码", "程序设计", "算法", "数据结构", "前端", "后端", "全栈",
        "机器学习", "深度学习", "人工智能",
        "python", "java", "javascript", "typescript", "c++", "c#", "golang",
        "rust", "php", "ruby", "swift", "kotlin", "html", "css", "sql", "mysql",
        "mongodb", "redis", "git", "github", "gitlab", "leetcode", "力扣",
        "linux", "docker", "kubernetes", "numpy", "pandas", "django", "flask",
        "spring", "vue", "react", "node", "npm", "pip", "scratch",
    ],
    "chinese": [
        "语文", "文言文", "古诗文", "古诗", "阅读理解", "作文", "造句", "拼音",
        "汉字", "成语", "病句", "修辞", "散文", "记叙文", "议论文", "唐诗",
        "宋词", "诗歌鉴赏", "名著导读", "现代文",
    ],
    "english": [
        "英语", "英文", "grammar", "vocabulary", "ielts", "toefl",
        "四级", "六级", "雅思", "托福", "新概念", "口语", "听力", "语法", "单词",
    ],
    "physics": [
        "物理", "力学", "电磁", "光学", "热学", "声学", "电路", "牛顿定律",
        "相对论", "physics", "mechanics", "electromagnetism",
    ],
    "chemistry": [
        "化学", "元素周期表", "分子式", "化学方程", "有机化学", "无机化学",
        "滴定", "chemistry", "chemical",
    ],
    "biology": [
        "生物", "细胞", "基因", "光合作用", "呼吸作用", "遗传", "生态系统",
        "新陈代谢", "biology", "genetics", "dna", "rna",
    ],
    "history": [
        "历史", "历史课", "朝代", "古代史", "近代史", "现代史", "世界史",
        "中国史", "辛亥革命", "工业革命", "文艺复兴", "history",
    ],
    "geography": [
        "地理", "地图", "经纬度", "经度", "纬度", "气候", "地形", "板块",
        "洋流", "geography",
    ],
    "politics": [
        "政治", "思想品德", "道德与法治", "哲学", "马原", "毛概",
    ],
}

# 命中前先剔除：这些 UI 复合词包含学科关键字，但不是学科内容（如"历史记录"）
SUBJECT_NEGATIVE_PHRASES = ["历史记录", "浏览历史", "清除历史", "搜索历史", "历史版本"]


def detect_subject(text):
    """按学科关键词打分返回 subject（math/programming/...）；无信号或打平返回 None。"""
    keywords = _cfg('subject_keywords', None) or DEFAULT_SUBJECT_KEYWORDS
    if not text:
        return None
    low = text.lower()
    for phrase in SUBJECT_NEGATIVE_PHRASES:
        low = low.replace(phrase, ' ')
    scores = {}
    for subject, kws in keywords.items():
        hits = [k for k in kws if _match_token(low, k)]
        if hits:
            scores[subject] = len(hits)
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    best, best_score = ranked[0]
    second_score = ranked[1][1] if len(ranked) > 1 else 0
    if best_score <= second_score:
        return None  # 两个学科命中数打平 → 学科不明确
    return best


def _get_running_processes(include_system=False):
    try:
        import psutil
    except Exception:
        return []
    running = []
    try:
        for proc in psutil.process_iter(['name']):
            try:
                name = (proc.info['name'] or '').lower()
                if name and (include_system or not any(s in name for s in SYSTEM_PROCESSES)):
                    running.append(name)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
    except Exception as e:
        logger.error(f"进程枚举失败: {e}")
    return running


def _get_foreground_process():
    """返回前台窗口所属进程名（小写）；无法获取时返回 None。
    修复：后台挂着的娱乐应用（QQ/Steam++/抖音守护等）不再污染进程信号，
    只有真正在前台的窗口进程参与判定。"""
    system = platform.system()
    try:
        if system == 'Windows':
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.WinDLL('user32', use_last_error=True)
            user32.GetForegroundWindow.argtypes = ()
            user32.GetForegroundWindow.restype = wintypes.HWND
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return None
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
            user32.GetWindowThreadProcessId.restype = wintypes.DWORD
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if not pid.value:
                return None
            import psutil
            return (psutil.Process(pid.value).name() or '').lower()
        elif system == 'Darwin':
            from AppKit import NSWorkspace
            name = NSWorkspace.sharedWorkspace().frontmostApplication().localizedName()
            return (name or '').lower()
        elif system == 'Linux':
            import subprocess
            out = subprocess.run(['xdotool', 'getactivewindow', 'getwindowpid'],
                                 capture_output=True, text=True)
            pid = out.stdout.strip()
            if pid.isdigit():
                import psutil
                return (psutil.Process(int(pid)).name() or '').lower()
    except Exception as e:
        logger.error(f"获取前台进程失败: {e}")
    return None


def analyze_processes(running_processes):
    """返回 (category, confidence, detail)。浏览器/java 视为中性（confidence=0，不贡献）。"""
    for proc in running_processes:
        proc = (proc or '').lower()
        for hint in BROWSER_HINTS:
            if _match_token(proc, hint):
                return ('idle', 0.0, f'browser:{proc}')
        for hint in AMBIGUOUS_PROCESS_HINTS:
            if _match_token(proc, hint):
                return ('idle', 0.0, f'ambiguous_proc:{proc}')
        for sp in STUDY_PROCESSES:
            if _match_token(proc, sp):
                return ('study', 0.90, f'study_proc:{proc}')
        for ep in ENTERTAINMENT_PROCESSES:
            if _match_token(proc, ep):
                return ('entertainment', 0.90, f'ent_proc:{proc}')
    return ('idle', 0.0, 'no_match')


def _domain_of(url):
    """从 URL 提取主域名（去 www. 前缀）。"""
    try:
        from urllib.parse import urlsplit
        host = (urlsplit(url).hostname or '').lower()
        if host.startswith('www.'):
            host = host[4:]
        return host
    except Exception:
        return ''


def _path_of(url):
    try:
        from urllib.parse import urlsplit
        p = urlsplit(url).path or ''
        return p.lower()
    except Exception:
        return ''


# 两栖站路径细分：domain → [(path 子串, 偏向)]。
# 命中偏向词则该两栖站给出弱学习/娱乐证据（+0.25），无命中则维持两栖平票（弃权交 OCR）。
# 仅在能读到浏览器 URL 时生效（见 browser_url；Chromium 多数情况读不到，此处为前向兼容）。
DEFAULT_URL_PATH_RULES = {
    'zhihu.com': [('question', 'study'), ('column', 'study'), ('pin', 'study'),
                  ('zvideo', 'entertainment'), ('video', 'entertainment')],
    'bilibili.com': [('read', 'study'), ('cheese', 'study'),
                     ('video', 'ambiguous'), ('bangumi', 'entertainment')],
    'youtube.com': [('/watch', 'ambiguous'), ('/edu', 'study'),
                    ('shorts', 'entertainment'), ('gaming', 'entertainment')],
    'baidu.com': [('wenku', 'study'), ('xueshu', 'study'), ('baike', 'study'),
                  ('tieba', 'entertainment'), ('video', 'entertainment')],
    'iqiyi.com': [('default', 'entertainment')],
    'youku.com': [('default', 'entertainment')],
}


def analyze_url(url):
    """把浏览器 URL 判为 study/entertainment/idle。

    策略：域名命中站点声誉表 → 高置信（0.9）；两栖站 → 走路径规则，命中偏向词给
    弱证据（0.55），无命中维持 idle（弃权）；域名未知 → idle（不贡献，交标题/OCR）。
    返回 (category, confidence, detail)。
    """
    if not url:
        return ('idle', 0.0, 'no_url')
    domain = _domain_of(url)
    if not domain:
        return ('idle', 0.0, 'bad_url')
    # 域名 → 站点声誉（取最长匹配的站点令牌）
    site_cat, site_token = None, None
    for token in SITE_REPUTATION.get('entertainment', []):
        if token in domain:
            return ('entertainment', 0.90, f'url_ent:{domain}')
    for token in SITE_REPUTATION.get('study', []):
        if token in domain:
            return ('study', 0.90, f'url_study:{domain}')
    # 两栖站：路径细分（匹配 domain+path，覆盖子域名如 baike.baidu.com）
    rules = _cfg('url_path_rules', DEFAULT_URL_PATH_RULES) or DEFAULT_URL_PATH_RULES
    for dkey, prules in rules.items():
        if dkey in domain:
            hay = domain + _path_of(url)
            for pat, bias in prules:
                if pat == 'default' or pat in hay:
                    if bias == 'study':
                        return ('study', 0.55, f'url_path:{dkey}/{pat}')
                    if bias == 'entertainment':
                        return ('entertainment', 0.55, f'url_path:{dkey}/{pat}')
                    break  # ambiguous → 维持两栖，弃权
            return ('idle', 0.0, f'url_ambiguous:{dkey}')
    return ('idle', 0.0, f'url_unknown:{domain}')


def _match_site(low_title):
    for token in SITE_REPUTATION.get('entertainment', []):
        if token in low_title:
            return 'entertainment', token
    for token in SITE_REPUTATION.get('study', []):
        if token in low_title:
            return 'study', token
    for token in SITE_REPUTATION.get('ambiguous', []):
        if token in low_title:
            return 'ambiguous', token
    return None, None


def analyze_title(title):
    """返回 (category, confidence, site_token, detail)。"""
    if not title:
        return ('idle', 0.0, None, 'empty')
    low = title.lower()
    site_cat, site_token = _match_site(low)

    ent_kw = config_manager.get('entertainment_keywords') or []
    study_kw = config_manager.get('study_keywords') or []

    # 两栖站点令牌不计入娱乐关键词，避免 bilibili/youtube 被自动判娱乐；
    # 关键词同样用边界感知匹配，避免 'lib' 误命中 'bilibili' 等子串问题
    ent_hits = [k for k in ent_kw if _match_token(low, k) and k not in AMBIGUOUS_SITE_TOKENS]
    study_hits = [k for k in study_kw if _match_token(low, k)]

    study_score = 0.0
    ent_score = 0.0
    if site_cat == 'study':
        study_score += 0.85
    elif site_cat == 'entertainment':
        ent_score += 0.85
    elif site_cat == 'ambiguous':
        study_score += 0.40
        ent_score += 0.40

    study_score += min(len(study_hits) * 0.30, 0.60)
    ent_score += min(len(ent_hits) * 0.30, 0.60)

    if site_cat == 'ambiguous':
        if study_hits and not ent_hits:
            study_score += 0.20
        elif ent_hits and not study_hits:
            ent_score += 0.20

    if study_score == 0 and ent_score == 0:
        return ('idle', 0.0, site_token, 'no_signal')

    # 两栖站（bilibili/youtube/百度…）无关键词佐证 → 学习/娱乐打平，
    # 不应默认判 study（鬼畜视频、综艺都曾因此误判）：弃权，交视觉兜底
    if abs(study_score - ent_score) < 1e-9:
        return ('idle', 0.0, site_token, 'ambiguous_tie')

    total = study_score + ent_score
    if study_score >= ent_score:
        cat = 'study'
        conf = study_score / total
    else:
        cat = 'entertainment'
        conf = ent_score / total
    conf = min(conf, 0.95)
    return (cat, round(conf, 3), site_token, f'site={site_cat}')


def fuse_signals(signals):
    """置信度感知融合。返回 (activity, decision_conf, scores, uncertain)。

    - 无任何有效信号（total<=0）→ ('unknown', uncertain=True)：规则未覆盖，
      交由调用方区分“真空闲”与“无法判定”，并触发视觉兜底。
    - 有信号但赢家分数过低 / 两可差距过小 → ('unknown', uncertain=True)。
    - 明确赢家 → study / entertainment。
    """
    scores = {'study': 0.0, 'entertainment': 0.0, 'idle': 0.0, 'unknown': 0.0}
    total = 0.0
    for s in signals:
        cat, w, cf = s['category'], s['weight'], s['confidence']
        if cat in scores and cf > 0 and w > 0:
            scores[cat] += w * cf
            total += w * cf
    if total <= 0:
        return 'unknown', 0.0, scores, True
    norm = {k: v / total for k, v in scores.items()}
    ranked = sorted(norm.items(), key=lambda x: -x[1])
    top_cat, top_val = ranked[0]
    second_val = ranked[1][1]
    if top_val < FUSION_MIN_CONF or (top_val - second_val) < FUSION_MARGIN:
        return 'unknown', round(top_val, 3), scores, True
    return top_cat, round(top_val, 3), scores, False


def resolve_idle_unknown(fg_process, title, activity):
    """区分「真正空闲」与「规则未覆盖」。

    返回 (activity, reason, uncertain)：
    - 无前台进程且无标题 → idle（锁屏/离开），reason=no_foreground，不触发视觉兜底
    - 前台是桌面外壳进程且没有窗口标题 → idle（桌面/搜索/锁屏界面），reason=desktop_shell
    - 其余有前台界面但规则未命中 → unknown（无法判定），reason=rules_uncovered，触发视觉兜底

    注意：不再根据键鼠最后输入时间判定 idle。视频、小说、网课等内容可以在
    没有点击/移动鼠标时持续进行；浏览器标题为空也不能证明用户离开，应交给 OCR。
    """
    if activity != 'unknown':
        return activity, 'signal', False
    low_title = (title or '').strip()
    fg_low = (fg_process or '').lower()
    is_shell = fg_low in DESKTOP_SHELL_PROCESSES
    if not fg_low and not low_title:
        return 'idle', 'no_foreground', False
    if is_shell and not low_title:
        return 'idle', 'desktop_shell', False
    return 'unknown', 'rules_uncovered', True


def _pick_decision_source(pconf, tconf, lconf, vision_label):
    """判定依据：视觉兜底优先，其次按权重顺序取有信号的来源。"""
    if vision_label:
        return vision_label
    if lconf and lconf > 0:
        return 'text_llm'
    if pconf and pconf > 0:
        return 'process'
    if tconf and tconf > 0:
        return 'title'
    return 'none'


def classify_from_signals(running_processes, title,
                          use_model=False, use_text_llm=False, use_vlm=False):
    """纯函数：给定 (进程列表, 窗口标题) 返回分类结果。供评测与测试使用（离线）。
    use_model 参数保留兼容：客户端 ONNX 视觉模型已下线，忽略。"""

    signals = []
    pcat, pconf, pdetail = analyze_processes(running_processes)
    if pconf > 0:
        signals.append({'category': pcat, 'weight': WEIGHTS['process'], 'confidence': pconf})
    tcat, tconf, site, tdetail = analyze_title(title)
    if tconf > 0:
        signals.append({'category': tcat, 'weight': WEIGHTS['title'], 'confidence': tconf})

    breakdown = {
        'process': (pcat, pconf, pdetail),
        'title': (tcat, tconf, site, tdetail),
    }

    lcat, lconf, lreason = None, 0.0, None
    if use_text_llm and _cfg('enable_text_llm', False):
        try:
            from .llm_judge import TextJudge
            judge = TextJudge()
            lcat, lconf, lreason = judge.judge(running_processes, title, site)
            if lconf > 0:
                signals.append({'category': lcat, 'weight': WEIGHTS['text_llm'], 'confidence': lconf})
            breakdown['text_llm'] = (lcat, lconf, lreason)
        except Exception as e:
            logger.error(f"文本LLM判级失败: {e}")

    activity, dconf, scores, uncertain = fuse_signals(signals)

    # 区分「真正空闲」与「规则未覆盖」（unknown）
    fg_proxy = running_processes[0] if running_processes else None
    activity, reason, uncertain = resolve_idle_unknown(fg_proxy, title, activity)

    breakdown['fusion'] = (activity, dconf, scores, uncertain)
    breakdown['reason'] = reason

    vcat, vconf = None, 0.0
    if uncertain and use_vlm and (_cfg('enable_vlm', False) or _cfg('enable_server_vision', False)):
        try:
            from .capture import capture_screen
            from .vlm_classifier import VLMClassifier
            img = capture_screen()
            vlm = VLMClassifier()
            vcat, vconf = vlm.classify(img)
            breakdown['vlm'] = (vcat, vconf, 'fallback')
            if vconf >= CONF_THRESHOLD and vcat in ('study', 'entertainment'):
                activity = vcat
        except Exception as e:
            logger.error(f"VLM兜底失败: {e}")

    breakdown['decision_source'] = _pick_decision_source(
        pconf, tconf, lconf, 'ocr' if (vconf >= CONF_THRESHOLD and vcat in ('study', 'entertainment')) else None)

    return activity, dconf, breakdown


# ---------------------------------------------------------------------------
# 兼容桩：原客户端 ONNX 视觉模型已下线（下载地址 404，视觉已迁服务端 OCR）。
# 保留类结构以兼容旧调用，但永不初始化、不参与判定。
# ---------------------------------------------------------------------------
class MLClassifier:
    def __init__(self):
        self._initialized = False
        self._init_attempted = False
        self._init_error = None

    def initialize(self):
        if self._init_attempted:
            return self._initialized
        self._init_attempted = True
        self._init_error = "视觉模型已下线，交由服务端 OCR 兜底"
        return False

    def is_initialized(self):
        return self._initialized

    def close(self):
        self._initialized = False
        self._init_attempted = False


ml_classifier = MLClassifier()


def get_active_window_title():
    try:
        system = platform.system()
        if system == 'Windows':
            try:
                import win32gui
                window = win32gui.GetForegroundWindow()
                return win32gui.GetWindowText(window)
            except ImportError:
                try:
                    import ctypes
                    from ctypes import wintypes
                    user32 = ctypes.WinDLL('user32', use_last_error=True)
                    user32.GetForegroundWindow.argtypes = ()
                    user32.GetForegroundWindow.restype = wintypes.HWND
                    user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
                    user32.GetWindowTextLengthW.restype = ctypes.c_int
                    user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
                    user32.GetWindowTextW.restype = ctypes.c_int

                    hwnd = user32.GetForegroundWindow()
                    length = user32.GetWindowTextLengthW(hwnd)
                    if length == 0:
                        return ""
                    buffer = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buffer, length + 1)
                    return buffer.value
                except Exception as e:
                    logger.error(f"Windows窗口标题获取失败: {e}")
                    return ""
        elif system == 'Darwin':
            try:
                from AppKit import NSWorkspace
                return NSWorkspace.sharedWorkspace().frontmostApplication().localizedName()
            except ImportError:
                try:
                    import subprocess
                    script = 'tell application "System Events" to get name of first application process whose frontmost is true'
                    result = subprocess.run(['osascript', '-e', script], capture_output=True, text=True)
                    return result.stdout.strip()
                except Exception as e:
                    logger.error(f"macOS窗口标题获取失败: {e}")
                    return ""
        elif system == 'Linux':
            try:
                import subprocess
                result = subprocess.run(['xdotool', 'getactivewindow', 'getwindowname'],
                                       capture_output=True, text=True)
                if result.returncode == 0:
                    return result.stdout.strip()
            except Exception as e:
                logger.error(f"Linux窗口标题获取失败: {e}")
                return ""
        return ""
    except Exception as e:
        logger.error(f"窗口标题获取失败: {e}")
        return ""


def _browser_display_title(url, raw_title):
    """浏览器日志只显示当前标签页的 URL；读不到 URL 才保留清理后的标题。"""
    if url:
        try:
            from urllib.parse import urlsplit
            parsed = urlsplit(url)
            return (parsed.netloc + (parsed.path or "/"))[:512]
        except Exception:
            return url[:512]
    # Edge 有时将其它标签页数量拼进窗口标题，不能把它当成当前页面内容。
    cleaned = re.sub(r"\s*和另外\s*\d+\s*个页面.*?(?:-|$)", "", raw_title or "", flags=re.I)
    cleaned = re.sub(r"\s*-\s*Microsoft Edge\s*$", "", cleaned, flags=re.I)
    return cleaned.strip()[:512]


# 视觉兜底节流：即使一直“不确定”，截图上传间隔也至少为 vision_min_interval 秒
# （避免无信号/锁屏等高频场景每 5 秒打一次服务端）
_VISION_MIN_INTERVAL = float(_cfg('vision_min_interval', 30))
_last_vision_ts = 0.0


def multimodal_fusion_analysis(tesseract_available=False, return_meta=False):
    """端到端分类（真实运行环境）。

    return_meta=False：返回 activity 字符串（保持向后兼容）。
    return_meta=True ：返回 (activity, meta)，meta 含 confidence/decision_source/reason/
                       uncertain，供 main.py 上报服务端记录判定依据。
    """
    signals = []
    breakdown = {}

    observed_processes = _get_running_processes(include_system=True)
    running = [
        name for name in observed_processes
        if not any(system_name in name for system_name in SYSTEM_PROCESSES)
    ]
    fg = _get_foreground_process()
    if fg:
        # 只分析“前台窗口所属进程”：后台娱乐应用（QQ/Steam++/抖音守护等）不再污染判定
        pcat, pconf, pdetail = analyze_processes([fg])
    else:
        pcat, pconf, pdetail = ('idle', 0.0, 'no_foreground')
    if pconf > 0:
        signals.append({'category': pcat, 'weight': WEIGHTS['process'], 'confidence': pconf})
    breakdown['process'] = (pcat, pconf, pdetail)

    # 浏览器地址栏 URL 信号（可选，best-effort）：前台是浏览器时尝试读取。
    # Chromium 在地址栏未聚焦时通常不暴露真实 URL（安全限制），读不到则跳过，
    # 由标题/OCR 兜底。URL 仅在标题无定论（no_signal / 两栖站平票）时介入，
    # 用更具体的路径证据打破平局——绝不与已定论的标题信号叠加（避免双重计入）。
    raw_title = get_active_window_title()
    url = None
    is_browser = fg and any(h in fg for h in BROWSER_HINTS)
    if is_browser:
        try:
            from .browser_url import get_browser_url
            url = get_browser_url()
        except Exception as e:
            logger.debug(f"浏览器 URL 信号不可用: {e}")
    title = _browser_display_title(url, raw_title) if is_browser else raw_title

    tcat, tconf, site, tdetail = analyze_title(title)
    if tconf > 0:
        signals.append({'category': tcat, 'weight': WEIGHTS['title'], 'confidence': tconf})
    breakdown['title'] = (tcat, tconf, site, tdetail)
    ucat, uconf, udetail = ('idle', 0.0, 'no_url')
    if url and tconf == 0:  # 仅当标题无定论时，URL 才作为补充证据
        ucat, uconf, udetail = analyze_url(url)
        if uconf > 0:
            signals.append({'category': ucat, 'weight': WEIGHTS['title'], 'confidence': uconf})
    breakdown['url'] = (ucat, uconf, udetail)

    image = None
    # EfficientNet-B0 仅作为可选影子探针：官方 ImageNet 权重没有 game/non-game
    # 输出层，因此绝不直接改变活动分类。真正的视觉兜底仍由下方 OCR/VLM 完成。
    breakdown['model'] = ('unknown', 0.0, 'efficientnet_probe_disabled')

    if _cfg('enable_text_llm', False):
        try:
            from .llm_judge import TextJudge
            judge = TextJudge()
            lcat, lconf, lreason = judge.judge(running, title, site)
            if lconf > 0:
                signals.append({'category': lcat, 'weight': WEIGHTS['text_llm'], 'confidence': lconf})
            breakdown['text_llm'] = (lcat, lconf, lreason)
        except Exception as e:
            logger.error(f"文本LLM判级失败: {e}")
            breakdown['text_llm'] = ('idle', 0.0, 'error')

    activity, dconf, scores, uncertain = fuse_signals(signals)

    # 区分「真正空闲」与「规则未覆盖」（unknown）：只有无前台窗口/桌面外壳才是 idle
    activity, reason, uncertain = resolve_idle_unknown(fg, title, activity)

    # 家长覆盖规则（标注飞轮）：权威覆盖规则判定——孩子自装应用等长尾
    # 全局关键词表追不上，家长看板标注一次即永久生效（优先级最高，跳过视觉兜底）
    override = None
    try:
        from .overrides import get_override
        override = get_override(fg, title)
    except Exception as e:
        logger.debug(f"覆盖规则匹配失败: {e}")
    if override and override[0] in ('study', 'entertainment', 'idle'):
        activity, dconf = override[0], override[1]
        reason, uncertain = 'parent_override', False
        logger.info(f"家长覆盖规则生效: {fg}/{title} -> {activity} (conf {dconf:.2f})")
    # 数据库全局规则位于家长覆盖规则之后、视觉兜底之前；断网自动回退内置规则。
    if not override:
        try:
            from .rule_cache import match_rule
            domain = (url or '').split('/')[2].split(':')[0] if url and '://' in url else ''
            remote_rule = match_rule(process=fg, title=title, domain=domain)
            if remote_rule:
                activity, dconf = remote_rule['activity'], 0.98
                reason, uncertain = 'database_rule', False
                logger.info(f"数据库规则生效: {remote_rule['signal_type']}={remote_rule['pattern']} -> {activity}")
        except Exception as e:
            logger.debug(f"数据库规则匹配失败: {e}")
    breakdown['override'] = override

    breakdown['fusion'] = (activity, dconf, scores, uncertain)
    breakdown['reason'] = reason

    # 视觉兜底（服务端 OCR / 本地 VLM），带节流
    global _last_vision_ts
    vision_overridden = False
    vision_subject = None
    if uncertain and (_cfg('enable_vlm', False) or _cfg('enable_server_vision', False)):
        now = time.time()
        if now - _last_vision_ts >= _VISION_MIN_INTERVAL:
            try:
                from .vlm_classifier import VLMClassifier
                if image is None:
                    from .capture import capture_screen
                    image = capture_screen()
                if _cfg('enable_efficientnet_probe', False):
                    try:
                        from .efficientnet_classifier import EfficientNetB0Probe
                        probe = EfficientNetB0Probe().inspect(image, top_k=5)
                        breakdown['model'] = (
                            probe.game_classification,
                            0.0,
                            {'latency_ms': probe.latency_ms,
                             'top_k': [item.label for item in probe.top_k]},
                        )
                        logger.info(
                            "EfficientNet-B0 影子探针（不参与决策）: %s",
                            breakdown['model'][2],
                        )
                    except Exception as probe_error:
                        breakdown['model'] = ('unknown', 0.0, f'error:{probe_error}')
                        logger.warning("EfficientNet-B0 影子探针失败: %s", probe_error)
                vlm = VLMClassifier()
                vcat, vconf = vlm.classify(image)
                breakdown['vlm'] = (vcat, vconf, 'fallback')
                _last_vision_ts = now
                if vconf >= CONF_THRESHOLD and vcat in ('study', 'entertainment'):
                    activity = vcat
                    dconf = vconf
                    reason = 'vision_fallback'
                    uncertain = False
                    vision_overridden = True
                    vision_subject = getattr(vlm, 'subject', None)
                    logger.info(f"视觉兜底判定: {vcat} (置信度 {vconf:.3f})")
            except Exception as e:
                logger.error(f"VLM兜底失败: {e}")
                breakdown['vlm'] = ('idle', 0.0, 'error')

    decision_source = _pick_decision_source(
        pconf, tconf, 0.0 if 'text_llm' not in breakdown else breakdown['text_llm'][1],
        'ocr' if (vision_overridden and _cfg('enable_server_vision', False)) else
        'vlm' if vision_overridden else None)
    if override:
        decision_source = 'parent_override'
    # 视觉兜底可能已更新最终活动/置信度，诊断明细必须反映最终结果。
    breakdown['fusion'] = (activity, dconf, scores, uncertain)
    breakdown['reason'] = reason
    breakdown['decision_source'] = decision_source

    # 学科细分：仅 study 时计算；视觉兜底返回的 subject 优先（服务端看过 OCR 全文，
    # 比窗口标题更准），否则用窗口标题本地兜底推一次。
    subject = None
    if activity == 'study':
        subject = vision_subject or detect_subject(title)

    logger.info(f"融合结果: {activity} (决策置信度 {dconf}) 明细 {breakdown}")
    if return_meta:
        meta = {
            'confidence': round(dconf, 3),
            'decision_source': decision_source,
            'reason': reason,
            'uncertain': uncertain,
            'vision_overridden': vision_overridden,
            'process': fg,               # 前台进程（unknown 诊断用）
            'title': title,              # 窗口标题（unknown 诊断用）
            'subject': subject,          # 学科细分（仅 study，可为 None）
            'observed_processes': list(dict.fromkeys(observed_processes)),
        }
        return activity, meta
    return activity

