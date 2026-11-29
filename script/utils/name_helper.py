"""
name_helper.py
从cms_hunter移植：获取随机动物名称(中文+拼音key)，运行期避免重复，耗尽自动重置
"""
import random
from typing import Tuple

# 动物名称列表（中英文对照，源自cms_hunter.py）
_ANIMAL_NAMES = [
    ("熊猫", "xiongmao"), ("老虎", "laohu"), ("狮子", "shizi"), ("大象", "daxiang"),
    ("长颈鹿", "changjinglu"), ("企鹅", "qie"), ("海豚", "haitun"), ("鲸鱼", "jingyu"),
    ("鲨鱼", "shayu"), ("海龟", "haigui"), ("海豹", "haibao"), ("海狮", "haishi"),
    ("北极熊", "beijixiong"), ("棕熊", "zongxiong"), ("黑熊", "heixiong"), ("浣熊", "huanxiong"),
    ("狐狸", "huli"), ("狼", "lang"), ("狗", "gou"), ("猫", "mao"),
    ("兔子", "tuzi"), ("松鼠", "songshu"), ("仓鼠", "cangshu"), ("刺猬", "ciwei"),
    ("蝙蝠", "bianfu"), ("鹰", "ying"), ("雕", "diao"), ("隼", "sun"),
    ("鹦鹉", "yingwu"), ("孔雀", "kongque"), ("天鹅", "tiane"), ("丹顶鹤", "dandinghe"),
    ("火烈鸟", "huolieniao"), ("猫头鹰", "maotouying"), ("啄木鸟", "zhuomuniao"),
    ("蝴蝶", "hudie"), ("蜜蜂", "mifeng"), ("蜻蜓", "qingting"), ("七星瓢虫", "qixingpiaochong"),
    ("蜘蛛", "zhizhu"), ("蝎子", "xiezi"), ("蜈蚣", "wugong"), ("蚂蚁", "mayi"),
    ("蜥蜴", "xiyi"), ("变色龙", "bianselong"), ("壁虎", "bihu"), ("蛇", "she"),
    ("鳄鱼", "eyu"), ("河马", "hema"), ("犀牛", "xiniu"), ("野牛", "yeniu"),
    ("羚羊", "lingyang"), ("斑马", "banma"), ("梅花鹿", "meihualu"), ("麋鹿", "milu"),
    ("骆驼", "luotuo"), ("羊驼", "yangtuo"), ("袋鼠", "daishu"), ("考拉", "kaola"),
    ("树懒", "shulan"), ("食蚁兽", "shiyishou"), ("穿山甲", "chuanshanjia"),
    ("金丝猴", "jinsihou"), ("猕猴", "mihou"), ("猩猩", "xingxing"), ("黑猩猩", "heixingxing"),
    ("大猩猩", "daxingxing"), ("狒狒", "feifei"), ("狐猴", "huhou"),
    ("猎豹", "liebao"), ("美洲豹", "meizhoubao"), ("雪豹", "xuebao"),
    ("云豹", "yunbao"), ("猞猁", "sheli"), ("狞猫", "ningmao"),
    ("水獭", "shuita"), ("海狸", "haili"), ("水豚", "shuitun"),
    ("龙猫", "longmao"), ("豚鼠", "tunshu"), ("毛丝鼠", "maosishu"),
    ("金毛", "jinmao"), ("拉布拉多", "labuladuo"), ("哈士奇", "hashiqi"),
    ("萨摩耶", "samoye"), ("柯基", "keji"), ("泰迪", "taidi"),
    ("缅因猫", "mianyinmao"), ("布偶猫", "buoumao"), ("英短", "yingduan"),
    ("美短", "meiduan"), ("暹罗猫", "xianluomao"), ("无毛猫", "wumao"),
    ("牦牛", "maoniu"), ("羚羊", "lingyang"),
    ("剑鱼", "jianyu"), ("金枪鱼", "jinqiangyu"), ("海马", "haima"),
    ("海星", "haixing"), ("海胆", "haidan"), ("珊瑚", "shanhu"),
    ("水母", "shuimu"), ("章鱼", "zhangyu"), ("乌贼", "wuzei"),
    ("鱿鱼", "youyu"), ("龙虾", "longxia"), ("螃蟹", "pangxie"),
    ("蜗牛", "woniu"), ("蛞蝓", "kuoyu"), ("蚯蚓", "qiuyin"),
    ("蚕", "can"), ("蝉", "chan"), ("蟋蟀", "xishuai"),
    ("螳螂", "tanglang"), ("蚂蚁", "mayi"), ("白蚁", "baiyi")
]

# 模块全局状态：记录已经使用过的动物中文名，进程生命周期内生效
_used_animal_names: set[str] = set()


def get_random_animal_name() -> Tuple[str, str]:
    """
    获取随机动物 (中文名称, 拼音key)
    - 运行时尽量不重复；全部耗尽后自动清空集合，重新循环
    :return: (chinese_name:str, pinyin_key:str)
    """
    global _used_animal_names
    # 筛选还没有使用过的条目
    available = [item for item in _ANIMAL_NAMES if item[0] not in _used_animal_names]

    # 全部耗尽，重置已使用集合
    if not available:
        _used_animal_names.clear()
        available = _ANIMAL_NAMES

    selected = random.choice(available)
    chinese, pinyin = selected
    _used_animal_names.add(chinese)
    return chinese, pinyin
