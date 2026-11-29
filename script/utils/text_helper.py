"""
文本处理：json清洗、正则、字符串工具
迁移原 clean_json_raw_text
"""
import re


def clean_json_raw_text(raw_text: str) -> str:
    """
    TVBox订阅源文本前置清洗，解析json之前调用
    处理：BOM、注释、尾部逗号、js包装、html垃圾、零宽字符等脏数据
    修复：proxy:// 被误识别为注释的bug
    """
    if not raw_text:
        return ""
    text = raw_text
    # 1. 移除 UTF-8 BOM
    text = text.replace("\ufeff", "")
    # 2. 清除各类零宽不可见字符、全角空格
    zero_width_pattern = re.compile(r"[\u2000-\u200F\u2028-\u202F\u3000]")
    text = zero_width_pattern.sub("", text)

    # 3. 移除单行注释 //
    # 不能破坏: http://  https://  proxy:// 这类url内的双斜杠
    def remove_single_line_comment(match):
        full_line = match.group(0)
        content_before_slash = match.group(1)
        # 判断行内//前面是不是协议头，是协议头则原样返回整行，不删除
        strip_pre = content_before_slash.rstrip()
        if strip_pre.endswith(("http:", "https:", "proxy:")):
            return full_line
        # 真正注释：保留//前面内容，删掉//及后面全部
        return content_before_slash.rstrip()

    # 匹配：捕获//之前全部内容，然后匹配//直到行尾
    text = re.sub(r"(.*?)(//.*?$)", remove_single_line_comment, text, flags=re.MULTILINE)

    # 4. 移除块注释 /*  */
    text = re.sub(r"/\*[\s\S]*?\*/", "", text)

    # 5. 剥离 js 包装: var xxx = {...}; const xxx = [...]
    match_obj = re.search(r"\{[\s\S]+\}", text)
    match_arr = re.search(r"\[[\s\S]+\]", text)
    if match_obj and match_arr:
        if match_obj.start() < match_arr.start():
            text = match_obj.group(0)
        else:
            text = match_arr.group(0)
    elif match_obj:
        text = match_obj.group(0)
    elif match_arr:
        text = match_arr.group(0)

    # 6. 剥离 html/script标签
    text = re.sub(r"</?script[^>]*>", "", text)
    text = re.sub(r"</?html[^>]*>", "", text)
    text = re.sub(r"</?body[^>]*>", "", text)

    # 7. 移除尾部js分号
    text = text.rstrip().rstrip(";")

    # 8. 修复数组/对象尾部多余逗号
    text = re.sub(r",\s*(\])", r"\1", text)
    text = re.sub(r",\s*(\})", r"\1", text)
    text = re.sub(r",\s*([}\]])", r"\1", text)

    # 9. 清理空行
    lines = text.splitlines()
    clean_lines = [ln.strip() for ln in lines if ln.strip()]
    text = "\n".join(clean_lines)
    return text
