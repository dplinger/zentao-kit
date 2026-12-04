"""Bug 描述模板：取站点「应用模板」下拉的模板，识别可填章节，把用户内容填进去。

**接口是页面链路，不是 REST。** `/index.php?m=user&f=ajaxGetTemplates&editor=steps&type=bug`
返回的是给前端下拉菜单用的 JSON，模板正文被包在 `applyTemplate('steps', "<JSON 字符串>")` 里，
要解两层 JSON 才能还原 HTML。`zt_usertpl` 表没有 REST 端点，只能走这条路，因此**没有版本承诺**：
解析失败要如实报错，不能当成「站点没有模板」。

**模板不是一段死文本**，常见形态是「骨架 + 待填空位 + 写给填写人看的提示」：

    [系统信息]  表格（访问地址/账号密码），不填
    [前提条件]  一句提示「如果是业主端的 Bug XXX 按需替换」
    [详细操作步骤]  「描述示例：…」+「1.」「2.」「3.」空编号
    [实际结果] [期望结果]  空段落

所以填充是「按章节定位 → 插入正文 → 清掉该章节里的占位提示」，不是整段替换；
识别不到章节时降级为「整份模板放进 steps」，由用户指定填到哪个章节。
"""

import html as html_lib
import json
import re

from auth import fetch_page
from common import SkillError, move_to_trash, state_dir

TEMPLATE_PATH = '/user-ajaxGetTemplates-steps-bug.html'
PREVIEW_NAME = 'bug-steps-preview.html'
PREVIEW_DIR = 'template-previews'
LEGACY = re.compile(r'^bug-steps-[0-9a-f]{8}\.html$')
CALL = re.compile(r"^applyTemplate\('([^']*)',\s*(.*)\)$", re.S)
P_BLOCK = re.compile(r'<p\b[^>]*>.*?</p>', re.S)
# 章节标题的两种写法：`[系统信息]` / `【前提条件】`，以及「详细操作步骤：」这类纯中文短标题
# （要求纯中文且不超过 6 字：`URL：`「请求：」这类字段标签里，英文的 URL 不该单独算章节）。
HEADINGS = (re.compile(r'^[\[【]([^\]】]{2,12})[\]】]$'),
            re.compile(r'^([\u4e00-\u9fa5]{2,6})[:：]$'))
STEP_WORDS = ('步骤', '复现', '重现', '操作过程')
DESC_WORDS = ('描述', '现象', '问题说明')


def text_of(value):
    """取纯文本：去脚本、去标签、反转义、压缩空白。"""
    text = re.sub(r'<(script|style)\b.*?</\1>', '', str(value or ''), flags=re.S | re.I)
    text = re.sub(r'<[^>]+>', ' ', text)
    return re.sub(r'\s+', ' ', html_lib.unescape(text)).strip()


def fetch(client):
    """拉取当前站点所有 Bug 步骤模板，按顺序编号。

    解析失败的条目直接跳过；一条都解析不出来时由调用方报错，避免把「接口变了」说成「没有模板」。
    """
    session = getattr(client, 'session', None)
    if not session:
        raise SkillError('读取 Bug 模板需要网页会话，请先完成登录（auth）。')
    raw = fetch_page(session, TEMPLATE_PATH)
    try:
        items = json.loads(raw)
    except ValueError:
        raise SkillError('模板接口没有返回 JSON（可能是会话失效或站点改版）。'
                         '模板未加载，可按普通流程填写重现步骤；也可到页面确认「应用模板」是否仍可用。') from None
    if not isinstance(items, list):
        raise SkillError('模板接口返回结构不符合预期，模板未加载。')
    result = []
    for item in items:
        hit = CALL.match(str(item.get('data-call') or '').strip())
        if not hit:
            continue
        try:
            body = json.loads(hit.group(2))
        except ValueError:
            continue
        if not isinstance(body, str) or not body.strip():
            continue
        result.append({'title': text_of(item.get('text')), 'html': body, 'own': 'trailingIcon' in item})
    for index, item in enumerate(result, 1):
        item['index'] = index
        item['chars'] = len(text_of(item['html']))
    return result


def sections(markup):
    """按段落里的短标题切出章节，记下每段的起止位置与规模。"""
    marks = []
    for match in P_BLOCK.finditer(markup):
        name = text_of(match.group(0))
        for pattern in HEADINGS:
            hit = pattern.match(name)
            if hit:
                marks.append({'name': hit.group(1).strip(), 'start': match.start(), 'end': match.end()})
                break
    for index, mark in enumerate(marks, 1):
        mark['index'] = index
        mark['stop'] = marks[index]['start'] if index < len(marks) else len(markup)
        body = markup[mark['end']:mark['stop']]
        mark['kind'] = 'table' if '<table' in body.lower() else 'text'
        mark['chars'] = len(text_of(body))
        mark['sample'] = text_of(body)[:60]
    return marks


def pick(marks, words):
    """按关键词找第一个命中的章节；顺序即优先级。"""
    for word in words:
        for mark in marks:
            if word in mark['name']:
                return mark
    return None


def step_section(marks):
    """可填「复现步骤/描述」的章节：先看步骤类标题，再看描述类。"""
    return pick(marks, STEP_WORDS) or pick(marks, DESC_WORDS)


def find_by_target(marks, target):
    """用户/模型指定的填充位置：章节序号或章节名（包含匹配）。"""
    value = str(target or '').strip()
    if not value:
        return None
    if value.isdigit():
        return next((mark for mark in marks if mark['index'] == int(value)), None)
    return pick(marks, (value,))


def is_placeholder(text):
    """模板里写给填写人看的占位/提示段落：填完应当消失。"""
    if not text:
        return True
    if re.match(r'^\d+[.、]?$', text):
        return True
    if len(text) <= 60 and ('示例' in text or text.startswith('填写') or '按需替换' in text):
        return True
    return False


def fill(markup, section, content):
    """把 content 插到章节标题之后，并删掉该章节范围内的占位段落。"""
    body = markup[section['end']:section['stop']]
    kept, cursor, removed = [], 0, 0
    for match in P_BLOCK.finditer(body):
        if is_placeholder(text_of(match.group(0))):
            kept.append(body[cursor:match.start()])
            cursor = match.end()
            removed += 1
    kept.append(body[cursor:])
    merged = markup[:section['end']] + content + ''.join(kept) + markup[section['stop']:]
    return merged, removed


def paragraphs(value):
    """纯文本描述转段落；`{imgN}` 原样保留，由上传后统一内嵌成图片。"""
    lines = str(value or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
    return ''.join('<p>' + html_lib.escape(line.strip()) + '</p>' for line in lines if line.strip())


def outline(marks):
    """结构大纲，供预览一行展示。"""
    return ' / '.join('[' + mark['name'] + ']' + ('表格' if mark['kind'] == 'table' else str(mark['chars']) + '字')
                      for mark in marks) or '未识别到章节'


def preview_path():
    """版式预览固定用同一个文件名，见 preview_file 的说明。"""
    return state_dir() / 'runs' / PREVIEW_NAME


def document(title, markup):
    """包一层最小 HTML，让浏览器按站点相近的字号与表格线显示模板。"""
    return ('<!doctype html><html><head><meta charset="utf-8"><title>' + title + '</title><style>'
            'body{font-family:system-ui,"Microsoft YaHei",sans-serif;max-width:900px;'
            'margin:24px auto;padding:0 16px;line-height:1.7}'
            'table{border-collapse:collapse}td{border:1px solid #999;padding:5px}'
            '</style></head><body>' + markup + '</body></html>')


def file_url(path):
    """本地文件转 `file:///` 链接：Markdown 里包成 `[名字](file:///…)` 才能点开。

    跨平台：Windows 的 `C:/Users/x/a.html` 本身没有前导斜杠，要补成 `file:///C:/Users/…`；
    macOS/Linux 的路径 `/Users/x/a.html` 已带前导斜杠，直接拼 `file:///` 会多出一个，
    变成 `file:////Users/x/a.html`（四斜杠），所以统一按「补足到一个前导斜杠」处理。
    路径里的空格按 URL 规则转 `%20`，否则 Markdown 链接会在空格处被截断。
    """
    text = str(path).replace('\\', '/').replace(' ', '%20')
    if not text.startswith('/'):
        text = '/' + text
    return 'file://' + text


def open_path(path):
    """给「表格里直接显示、供宿主识别成可点链接」的完整路径，统一正斜杠。

    实测：WorkBuddy 认的是**正文里的完整路径文本**（`C:/Users/…/1.html`），点一下直接打开；
    `[1.html](file:///…)` 反而被当纯文本显示，只写文件名又认不出。
    Codex 认反斜杠路径。正斜杠在这两种宿主里都能被识别，所以统一输出正斜杠形式。
    """
    return str(path).replace('\\', '/')


def render_previews(catalogue):
    """把每个模板渲染成可浏览的 HTML，供用户点开看版式。

    表格里放「正文字数」对用户没有决策价值——用户要看的是模板长什么样、有没有自己要填的章节，
    所以清单改成给预览文件：一个模板一个文件，文件都在固定目录下、每次覆盖。
    只保留逐条预览，不再生成汇总页（用户要的是候选清单里那一行能点开，不是另开一整页看全部）。
    模板减少时多出来的旧文件清掉。
    """
    folder = state_dir() / 'runs' / PREVIEW_DIR
    folder.mkdir(parents=True, exist_ok=True)
    fresh = set()
    for item in catalogue:
        name = str(item['index']) + '.html'
        with (folder / name).open('w', encoding='utf-8', newline='\n') as handle:
            handle.write(document(item['title'], item['html']))
        item['preview'] = name
        item['preview_path'] = str(folder / name)
        item['open_path'] = open_path(folder / name)
        item['preview_url'] = file_url(folder / name)
        fresh.add(name)
    for stale in folder.glob('*.html'):
        if stale.name not in fresh and not stale.is_symlink():
            try:
                move_to_trash(stale, state_dir())
            except SkillError:
                pass
    return {'dir': str(folder)}


def preview_file(markup):
    """把最终重现步骤落成可浏览的 HTML，返回路径。

    **文件名固定、每次覆盖**：一次建 Bug 里换模板或反复预览只会留这一份，
    提交成功后由 execute 移入回收站，不会因为 review 变化散落一堆文件。
    旧版按 review 命名的 `bug-steps-<8位hex>.html` 顺手清掉。
    """
    path = preview_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    for stale in path.parent.glob('bug-steps-*.html'):
        if LEGACY.match(stale.name) and not stale.is_symlink():
            try:
                move_to_trash(stale, state_dir())
            except SkillError:
                pass
    with path.open('w', encoding='utf-8', newline='\n') as handle:
        handle.write(document('Bug 重现步骤预览', markup))
    return str(path)
