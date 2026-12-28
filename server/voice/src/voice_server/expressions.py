"""Direct, current-turn eye commands shared by voice and local text input."""

import re

_NAMES = {
    "idle": ("待机", "正常", "默认", "平静"),
    "listening": ("聆听", "倾听", "听讲", "听话"),
    "thinking": ("思考", "沉思", "想事情"),
    "speaking": ("说话", "讲话", "播报"),
    "happy": ("开心", "高兴", "快乐", "微笑", "笑脸"),
    "sad": ("难过", "伤心", "悲伤", "委屈", "哭泣"),
    "angry": ("生气", "愤怒", "发怒"),
    "surprised": ("惊讶", "吃惊", "震惊", "惊喜"),
    "sleeping": ("睡觉", "睡眠", "困倦", "打瞌睡", "犯困", "闭眼"),
}
_STATES = {word: state for state, words in _NAMES.items() for word in words}
EYE_ACTIONS = frozenset("eye_" + state for state in (*_NAMES, "blink"))


def browser_action(emotion: str) -> str | None:
    if emotion in EYE_ACTIONS:
        return emotion
    if emotion in {"happy", "angry", "sad", "thinking", "surprised"}:
        return "eye_" + emotion
    if emotion == "sleepy":
        return "eye_sleeping"
    return None


def eye_command(text: str) -> str | None:
    """Never infer an action from conversation history, a quotation or a partial match."""
    words = re.sub(r"[\s，,。.!！?？、]+", "", text)
    words = re.sub(r"^(?:(?:你好|小智|小知|小助手|小机器人|请你?|麻烦你?|帮我|给我|你能不能|你能|你可以)){0,4}", "", words)
    words = re.sub(r"(?:给我看|好吗|好不好|可以吗|一下吧|吧|呀|呗|吗)$", "", words)
    if re.fullmatch(r"(?:再)?眨(?:一?下|一?眨|一次|个)?(?:眼睛|眼|双眼)(?:一下)?", words):
        return "eye_blink"
    if words in {"笑一笑", "笑一个", "笑一下", "笑笑", "微笑一下"}:
        return "eye_happy"
    if words in {"睁开眼睛", "恢复正常", "恢复默认表情", "恢复原来的表情"}:
        return "eye_idle"
    if words in {"闭上眼睛", "闭一下眼睛", "闭眼", "闭上眼"}:
        return "eye_sleeping"
    match = re.fullmatch(
        r"(?P<verb>做出|做|来|换成|换|切换到|切换成|显示|表现出|露出|摆出|模仿|装作|变得|变成|表演|用)?"
        r"(?:一个|个|一下)?(?P<name>[\u4e00-\u9fff]{2,4}?)(?:的)?"
        r"(?P<suffix>表情|样子|眼神|模式|状态|一点|一下)?", words,
    )
    if match and (match["verb"] or match["suffix"]) and match["name"] in _STATES:
        return "eye_" + _STATES[match["name"]]
    return None


def reply_emotion(sentence: str) -> tuple[str, str]:
    """Choose a short reaction from the first spoken sentence, without another model call."""
    for pattern, emoji, emotion in (
        ("难过|伤心|遗憾|别哭|抱抱|心疼|不开心", "😢", "sad"),
        ("太过分|气死|愤怒|生气", "😠", "angry"),
        ("居然|竟然|没想到|惊讶|哇[！!，]", "😮", "surprised"),
        ("晚安|睡个好觉|困了", "😴", "sleepy"),
        ("想一想|让我想想|思考", "🤔", "thinking"),
        ("你好|早上好|开心|真棒|恭喜|哈哈|高兴|太好了", "🙂", "happy"),
    ):
        if re.search(pattern, sentence):
            return emoji, emotion
    return "😐", "neutral"
