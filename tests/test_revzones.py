"""反搜证据分区与「标签 vs 来源标题」的回归测试。

现场事故（青岛海军博物馆那张）：结果是**百色起义纪念碑**，偏差 1900 公里。

    图中可能是百色起义纪念碑          ← 语义标签（1 句猜测）
    相关商品
      4K广西百色起义纪念馆纪念碑…右江风景航拍视频素材   ← 标签的回声
      天坛公园+中国国家博物馆手机智能讲解              ← 顺带污染了地名抽取
    图片来源
      暑假旅游运动开启畅游青岛之海军博物馆 —— 度小视
      国内唯一的海军博物馆…              —— 抖音
      青岛中国人民解放军海军博物馆        —— 美篇
      雕塑总长44.2米，《走向深蓝》献礼建党百年 —— 搜狐号

模型把商品标题当成"独立互证"，于是"标签说百色 + 商品也说百色"看起来像两条证据，
实际是同一条被数了两遍。真正的独立证据（4 条来源标题）指向青岛，被降级成了"备选"。

这个测试锁三件事：
1. 三块必须切得开；
2. 只有标签支持的候标 tag_only；
3. 商品标题不得进入"疑似地名"抽取。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import pipeline, revsearch

FAIL: list[str] = []
PAGE = """识图一下
文字提取
解放双手的文档编辑神器来了！
手机端拍照提取文字后，可一键传输到电脑端进行复制编辑。
知道啦
图中可能是百色起义纪念碑
相关商品
全部
图书
￥6.99
4K广西百色起义纪念馆纪念碑英雄纪念碑城市右江风景航拍视频素材
淘宝
￥10.00
天坛公园+中国国家博物馆手机智能讲解
淘宝
图片来源
暑假旅游运动开启畅游青岛之海军博物馆
度小视
国内唯一的海军博物馆。阳光明媚我们山海奔赴行少先队礼，看战 - 抖音
青岛中国人民解放军海军博物馆
美篇
[围观] 雕塑总长44.2米，惠安制造《走向深蓝》献礼建党百年_海丰
搜狐号
相似图片
辅 助
模 式"""

# 期望的"来源标题"（去站点、去 UI 杂字）
NAVY = "青岛中国人民解放军海军博物馆"


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAIL.append(msg)
        print(f"  FAIL {msg}")


def test_split() -> None:
    print("[1] 结果页分区")
    z = revsearch.split_zones(PAGE)
    check(z["tags"] == ["百色起义纪念碑"], f"标签切错了：{z['tags']}")
    check(len(z["products"]) == 4, f"商品区应含 4 行（2 标题+2 站点），得到 {z['products']}")
    check(any("右江" in p for p in z["products"]), "商品区没拿到那条广西素材")
    check(not any("右江" in s["title"] for s in z["sources"]), "商品标题漏进了来源区")
    check(len(z["sources"]) == 4, f"来源区应有 4 条标题，得到 {len(z['sources'])}: {z['sources']}")
    check(z["sources"][0]["title"] == "暑假旅游运动开启畅游青岛之海军博物馆",
          f"第一条来源标题不对：{z['sources'][0]}")
    check(z["sources"][0]["site"] == "度小视", f"站点没配上：{z['sources'][0]}")
    # UI 杂字不能混进来
    for junk in ("相似图片", "辅 助", "模 式", "全部", "图书"):
        check(all(junk not in s["title"] for s in z["sources"]), f"来源标题里混进了 UI 文字 {junk!r}")

    # 没有分区标题时不能崩，也不能瞎猜
    empty = revsearch.split_zones("图中可能是某地标\n随便一段话")
    check(empty["tags"] == ["某地标"], f"无分区时标签也没拿到：{empty}")
    check(empty["products"] == [] and empty["sources"] == [], "无分区时不该凭空造出商品/来源")


def test_support() -> None:
    print("[2] 来源票数与 tag_only")
    rev = revsearch.split_zones(PAGE)
    rev["titles"] = []

    check(pipeline._support(NAVY, rev) >= 3,
          f"「{NAVY}」应被 ≥3 条来源标题支持，实际 {pipeline._support(NAVY, rev)}")
    check(pipeline._support("百色起义纪念碑", rev) == 0,
          f"「百色起义纪念碑」不该有来源票，实际 {pipeline._support('百色起义纪念碑', rev)}")
    check(pipeline._support("天坛公园", rev) == 0,
          "「天坛公园」只是商品标题，不该有来源票")

    check(pipeline._tag_only("百色起义纪念碑", rev), "只靠标签的候选没被标记")
    check(not pipeline._tag_only(NAVY, rev), "有 4 条来源支持的候选被误标成 tag_only")
    # 跟标签毫无关系的候选不受牵连（标签认出纪念碑，候选是"青岛"这种上级地名）
    check(not pipeline._tag_only("青岛市", rev), "与标签无关的候选被牵连了")

    # 没有标签时（没跑反搜/标签为空）不能批量误杀
    blank = {"tags": [], "sources": [], "titles": []}
    check(not pipeline._tag_only("任意地方", blank), "没有标签时不该标 tag_only")


def test_votes() -> None:
    print("[3] 票数表")
    rev = revsearch.split_zones(PAGE)
    votes = pipeline._source_votes(rev["sources"])
    names = dict(votes)
    check(votes, "一条重复地名都没数出来")
    check(len(votes) < 3, f"票数表太散，起不到区分作用：{votes}")
    check(all(v >= 2 for v in names.values()), f"票数表里混进了只出现 1 次的：{names}")
    print("  票数:", votes)


def test_title_text() -> None:
    print("[4] 疑似地名抽取不吃商品标题")
    rev = revsearch.split_zones(PAGE)
    rev["titles"] = []
    txt = pipeline._title_text({"evidence": {"reverse": rev}})
    check(NAVY in txt or "海军博物馆" in txt, f"来源标题没进抽取文本：{txt!r}")
    check("右江" not in txt, "商品标题混进了抽取文本（会凭空抽出一个错地名）")
    check("天坛公园" not in txt, "商品标题混进了抽取文本")
    check("百色" not in txt, "语义标签不该进地名抽取（标签只算 1 票，不该直接当候选来源）")


def main() -> int:
    test_split()
    test_support()
    test_votes()
    test_title_text()
    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项：")
        for f in FAIL:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
