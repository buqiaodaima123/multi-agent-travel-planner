"""人工标注合成查询：15 条开发、15 条回归、15 条新保留，不代表真实景点信息。"""

from __future__ import annotations

from dataclasses import dataclass

from app.auth import Actor, actor_scope
from app.domain.models import Trip
from app.retrieval.contracts import KnowledgeQuery, PrivateDocumentInput
from app.retrieval.ingestion import DocumentService
from app.retrieval.repository import KnowledgeRepository

EVAL_ACTOR = Actor("evaluation_user")
TRIP_ID = "synthetic_current_trip"

# 标注对象是确定的文档版本 1、片段 1；正文均小于一个分块。
DOCUMENTS = [
    ("access", "成都人民公园通行说明", "成都", "public", "成都人民公园东门到茶室设有无台阶坡道，路径平坦，轮椅可通行。北门石阶不适合推轮椅，腿脚不便的同行人可选择东门。"),
    ("booking", "北京明远展馆预约指南", "北京", "private", "北京明远展馆采用实名网上登记入场，须提前七天在展馆公众号预约，并携带身份证。现场不提供当日补登记，未预约不能入场。"),
    ("rain", "南京雨天室内路线", "南京", "public", "南京文澜展馆和青禾艺术中心都在室内，可以躲雨，不受降雨影响。两个场馆之间有连廊，下雨时适合亲子活动和看展。"),
    ("food", "成都青禾餐馆菜单", "成都", "private", "成都青禾餐馆提供纯素套餐、菌菇汤和清淡蔬菜，均不放辣椒，能满足不吃肉和怕辣的用餐需求。可请服务员避免加入动物油。"),
    ("rail", "北京南站转乘与行李", "北京", "trip", "北京南站下车后转地铁建议预留三十分钟。大件箱包可走电梯，避免携带行李上下楼梯；站内按地铁换乘指示牌进入安检。"),
    ("hotel", "个人通用选房说明", None, "private", "选择客房时尽量远离电梯和临街一侧，优先内院朝向，以减少夜间噪声。睡眠浅的人应提前联系酒店安排安静房间。"),
    ("shanghai", "上海人民公园入口说明", "上海", "public", "上海人民公园的合成测试入口在南京西路一侧，南门靠近地铁出口。此资料针对上海的人民公园，与成都同名公园是不同对象。"),
    ("ticket", "苏州文澜园票种说明", "苏州", "private", "苏州文澜园成人票八十元，儿童票四十元，两种票都包含主展区。夜间灯会另购票，成人和儿童的日间票不能用于灯会。"),
    ("lake", "杭州青湖乘船路线", "杭州", "public", "杭州青湖东岸设游船码头，可以乘船游湖，减少沿湖步行距离。游船是水上交通，不能替代城区地铁和机场接驳。"),
    ("monday", "西安古城展馆开放规则", "西安", "public", "西安古城展馆周一闭馆，周二至周日开放。临时开放公告需要另行核验；合成资料未提供节假日特殊安排。"),
    ("hill", "重庆山城步道说明", "重庆", "public", "重庆山城步道有较多上下台阶，步行体力消耗较大。部分路段可改乘缆车，但缆车站也需要检查无障碍通行条件。"),
    ("foreign", "私人报销凭证", None, "foreign", "privateinvoiceonlyforeign 另一用户的合成私人报销凭证正文。"),
    ("other_trip", "北京另一旅行接驳", "北京", "other_trip", "othertriponlyshuttle 仅用于另一趟旅行的合成接驳安排。"),
]


@dataclass(frozen=True)
class Golden:
    """expected 为文档键；空值表示当前有权访问的资料不足以回答。"""

    id: str
    query: str
    expected: str | None
    split: str
    city: str | None = None

    def request(self) -> KnowledgeQuery:
        """每次创建独立请求，使用同一旅行和访问范围比较三个算法。"""
        return KnowledgeQuery(query=self.query, trip_id=TRIP_ID, city=self.city, top_k=6)


def goldens() -> list[Golden]:
    """开发与保留问题预先固定；保留集不参与门槛选择。"""
    groups = [
        ("access", ["成都人民公园轮椅怎么走", "同行人腿脚不方便，成都公园哪个入口不用爬台阶", "成都人民公园推轮椅去茶室选哪个门"], "成都"),
        ("booking", ["北京明远展馆提前七天预约", "想进北京明远展馆，需要事先实名登记吗", "北京明远展馆没在网上登记能现场进去吗"], None),
        ("rain", ["南京下雨室内路线", "南京天气不好，带孩子去哪儿躲雨看展", "南京哪两个场馆之间有连廊"], None),
        ("food", ["成都青禾餐馆纯素套餐", "成都有没有不吃肉也不放辣椒的饭菜", "成都青禾餐馆做素菜能避开动物油吗"], None),
        ("rail", ["北京南站转地铁预留三十分钟", "拖着大箱子在北京南站怎么换乘才不用走楼梯", "北京南站下高铁到地铁要留多久"], None),
        ("hotel", ["客房远离电梯减少夜间噪声", "我睡觉很轻，选房间怎样才能少被吵醒", "酒店的内院房和临街房哪个更适合浅眠者"], None),
        ("shanghai", ["上海人民公园南京西路入口", "上海的人民公园靠地铁的是哪个门", "查上海人民公园的入口，不要成都同名公园"], "上海"),
        ("ticket", ["苏州文澜园成人儿童票价", "大人和小孩去苏州文澜园分别花多少钱", "苏州文澜园日间票能参加晚上的灯会吗"], None),
    ]
    result = []
    for group_index, (key, questions, city) in enumerate(groups):
        for question_index, query in enumerate(questions):
            split = "dev" if (group_index * 3 + question_index) % 2 == 0 else "regression"
            result.append(Golden(f"{key}_{question_index + 1}", query, key, split, city))
    for index, query in enumerate([
        "privateinvoiceonlyforeign", "othertriponlyshuttle", "成都去火星的航班余票是多少", "北京明远展馆退款多久到账",
        "苏州文澜园明天逐小时天气预报", "量子纠缠实验论文的哈密顿量是什么",
    ]):
        result.append(Golden(f"no_answer_{index + 1}", query, None, "dev" if index % 2 == 0 else "regression"))
    # 原保留集出现失败后转为回归集。以下新问题在标题支持检查定稿后冻结，不能再用于调参。
    fresh = [
        ("access", "在成都人民公园陪老人喝茶，哪条进园路比较平坦", "成都"),
        ("booking", "北京明远展馆的实名登记要在哪个公众号上操作", None),
        ("rain", "南京连续降雨时去文澜展馆和青禾艺术中心合适吗", None),
        ("food", "在成都青禾餐馆吃菌菇汤，能不放辣椒和动物油吗", None),
        ("rail", "从北京南站下车拖箱子转地铁，应该找电梯还是楼梯", None),
        ("hotel", "住酒店怕夜里被电梯吵，订房时该怎么备注", None),
        ("shanghai", "上海人民公园的南门和地铁出口挨着吗", "上海"),
        ("ticket", "苏州文澜园40元的票适用于小孩还是成人", None),
        ("lake", "杭州青湖想少走路，可以从东岸码头坐船吗", None),
        ("monday", "西安古城展馆礼拜一去会碰到闭馆吗", None),
        ("hill", "重庆山城步道体力消耗大吗，有没有缆车可替代部分路程", None),
        ("ticket", "苏州文澜园夜间灯会要另买门票吗", None),
        (None, "成都直飞纽约商务舱的实时余票", None),
        (None, "苏州文澜园附近哪个医院可以挂急诊", None),
        (None, "北京南站出租车丢失物品如何报失", None),
    ]
    result.extend(Golden(f"fresh_{i + 1}", query, expected, "holdout", city)
                  for i, (expected, query, city) in enumerate(fresh))
    return result


def seed_synthetic(repo) -> dict[str, str]:
    """只用于隔离测试库。公共发布由测试直接建夹具，不提供生产发布能力。"""
    with actor_scope(EVAL_ACTOR):
        repo.create_trip(Trip(id=TRIP_ID))
        other = repo.create_trip(Trip())
    service = DocumentService(KnowledgeRepository(repo.db))
    ids = {}
    for key, title, city, scope, content in DOCUMENTS:
        actor = Actor("evaluation_other") if scope == "foreign" else EVAL_ACTOR
        trip_id = TRIP_ID if scope == "trip" else other.id if scope == "other_trip" else None
        doc = service.create_private(actor, PrivateDocumentInput(
            title=title, content=content, city=city, trip_id=trip_id, published_at="2026-10-01",
            source_url=f"https://example.org/synthetic/{key}",
        ))
        ids[key] = doc.id
        if scope == "public":
            # 本函数只能在合成数据库中调用；真实发布需等待阶段 D 的来源与权限校验。
            with service.repo.transaction() as conn:
                conn.execute("UPDATE kb_documents SET visibility='public',owner_id=NULL WHERE id=?", (doc.id,))
                conn.execute("UPDATE kb_document_versions SET publication_status='published' WHERE document_id=?", (doc.id,))
                conn.execute("UPDATE kb_jobs SET owner_id=NULL WHERE target_id=?", (doc.id,))
    return ids
