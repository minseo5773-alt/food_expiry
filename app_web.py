"""
냉장고 웹 매니저 (통합 버전)
- 바코드 등록
- 레시피 추천 (Gemini + 내장 폴백)
- 낭비 분석 (카테고리별 차트, TOP10, 구매 조언)
- 유통기한 색상 관리 (RED/YELLOW/GREEN/GRAY)
- RED 자동 알림 (데스크탑 + 텔레그램)
"""

from __future__ import annotations

import json
import os
import random
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from dotenv import load_dotenv
from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for

# 선택적 의존성 (없어도 앱은 동작)
try:
    from plyer import notification as desktop_notify
    HAS_PLYER = True
except ImportError:
    HAS_PLYER = False

try:
    import requests
    HAS_REQUESTS = True
except ImportError:
    HAS_REQUESTS = False

try:
    from services.gemini_service import GeminiError, generate_recipes_from_fridge
    HAS_GEMINI = True
except ImportError:
    HAS_GEMINI = False

    class GeminiError(Exception):
        pass

    def generate_recipes_from_fridge(items, top_n=3):
        raise GeminiError("Gemini 서비스가 설치되지 않았습니다.")


load_dotenv()


# ========== 설정 ==========
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
FRIDGE_DATA_FILE = DATA_DIR / "fridge.json"
ALERT_STATE_FILE = DATA_DIR / "alerts_state.json"

URGENCY_WINDOW_DAYS = 30
DESKTOP_ALERT_TIMEOUT_SEC = 8
BACKGROUND_CHECK_INTERVAL_SEC = 30

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


# ========== 바코드 ↔ 식품명 매핑 ==========
BARCODE_MAP = {
    "880100700001": ("가지", "채소"),
    "880100700002": ("우유", "유제품"),
    "880100700003": ("양파", "채소"),
    "880100700004": ("달걀", "유제품"),
    "880100700005": ("두부", "기타"),
    "880100700006": ("버섯", "채소"),
    "880100700007": ("베이컨", "육류"),
    "880100700008": ("감자", "채소"),
    "880100700009": ("당근", "채소"),
    "880100700010": ("대파", "채소"),
    "880100700011": ("닭가슴살", "육류"),
    "880100700012": ("연어", "수산"),
    "880100700013": ("토마토", "채소"),
    "880100700014": ("바나나", "과일"),
    "880100700015": ("식빵", "곡물"),
}


# ========== 카테고리 자동 추정 룰 (낭비 분석 코드 기반) ==========
CATEGORIES = ["유제품", "육류", "채소", "과일", "곡물", "수산", "즉석식품", "기타"]

INFER_RULES = [
    # 유제품
    {"keywords": ["계란", "달걀"], "category": "유제품", "days": 21},
    {"keywords": ["우유", "멸균우유", "저지방우유"], "category": "유제품", "days": 7},
    {"keywords": ["요거트", "요구르트", "그릭요거트"], "category": "유제품", "days": 10},
    {"keywords": ["치즈", "슬라이스 치즈", "크림치즈"], "category": "유제품", "days": 30},
    # 육류
    {"keywords": ["닭가슴살", "닭"], "category": "육류", "days": 2},
    {"keywords": ["소고기", "불고기", "차돌"], "category": "육류", "days": 2},
    {"keywords": ["돼지고기", "목살", "삼겹살"], "category": "육류", "days": 2},
    {"keywords": ["햄", "베이컨"], "category": "육류", "days": 5},
    {"keywords": ["소시지"], "category": "육류", "days": 3},
    # 수산
    {"keywords": ["연어"], "category": "수산", "days": 2},
    {"keywords": ["새우"], "category": "수산", "days": 2},
    {"keywords": ["오징어"], "category": "수산", "days": 2},
    {"keywords": ["고등어"], "category": "수산", "days": 2},
    {"keywords": ["대구", "생선"], "category": "수산", "days": 2},
    # 채소
    {"keywords": ["상추", "양상추"], "category": "채소", "days": 3},
    {"keywords": ["시금치", "어린잎"], "category": "채소", "days": 3},
    {"keywords": ["브로콜리"], "category": "채소", "days": 7},
    {"keywords": ["토마토", "방울토마토"], "category": "채소", "days": 7},
    {"keywords": ["당근"], "category": "채소", "days": 14},
    {"keywords": ["감자", "고구마"], "category": "채소", "days": 14},
    {"keywords": ["양파"], "category": "채소", "days": 30},
    {"keywords": ["파", "대파"], "category": "채소", "days": 4},
    {"keywords": ["가지"], "category": "채소", "days": 5},
    {"keywords": ["버섯"], "category": "채소", "days": 5},
    # 과일
    {"keywords": ["바나나"], "category": "과일", "days": 7},
    {"keywords": ["사과"], "category": "과일", "days": 30},
    {"keywords": ["블루베리", "딸기", "라즈베리", "포도"], "category": "과일", "days": 5},
    {"keywords": ["키위"], "category": "과일", "days": 10},
    # 곡물/빵
    {"keywords": ["쌀"], "category": "곡물", "days": 365},
    {"keywords": ["식빵", "빵"], "category": "곡물", "days": 3},
    {"keywords": ["파스타", "면", "밀가루"], "category": "곡물", "days": 180},
    # 즉석식품
    {"keywords": ["라면"], "category": "즉석식품", "days": 180},
    {"keywords": ["피자", "냉동피자"], "category": "즉석식품", "days": 90},
    {"keywords": ["만두"], "category": "즉석식품", "days": 90},
    {"keywords": ["볶음밥", "냉동밥"], "category": "즉석식품", "days": 60},
    # 두부 (육류/수산 외 단백질)
    {"keywords": ["두부"], "category": "기타", "days": 7},
]


def normalize_name(name: str) -> str:
    return "".join((name or "").split()).lower()


def infer_category_and_days(food_name: str) -> Tuple[str, int]:
    """음식 이름으로 카테고리와 권장 보관일을 추정."""
    n = normalize_name(food_name)
    if not n:
        return ("기타", 7)

    best = None
    best_score = 0
    best_len = 0

    for rule in INFER_RULES:
        score = 0
        len_sum = 0
        for kw in rule["keywords"]:
            kw_n = normalize_name(kw)
            if kw_n and kw_n in n:
                score += 1
                len_sum += len(kw_n)

        if score > best_score or (score == best_score and score > 0 and len_sum > best_len):
            best_score = score
            best_len = len_sum
            best = rule

    if not best:
        return ("기타", 7)
    return (best["category"], best["days"])


# ========== 데이터 모델 ==========
@dataclass
class FoodItem:
    """통합 식품 항목.
    - 레시피 추천: name, expiry_date 사용
    - 낭비 분석: name, category, quantity, expiry_date 사용
    - 유통기한 관리: 전 필드 사용
    """
    id: int
    name: str
    category: str
    quantity: int
    purchase_date: str  # YYYY-MM-DD
    expiry_date: str  # YYYY-MM-DD
    input_method: str  # "barcode" | "manual"
    registered_on: str

    def days_left(self) -> int:
        try:
            exp = datetime.strptime(self.expiry_date, "%Y-%m-%d").date()
            return (exp - date.today()).days
        except (ValueError, TypeError):
            return 999

    def urgency_rate(self) -> float:
        d = self.days_left()
        if d <= 0:
            return 1.0
        if d >= URGENCY_WINDOW_DAYS:
            return 0.0
        return (URGENCY_WINDOW_DAYS - d) / URGENCY_WINDOW_DAYS

    def color_group(self) -> str:
        d = self.days_left()
        if d < 0:
            return "GRAY"
        if d <= 2:
            return "RED"
        if d <= 7:
            return "YELLOW"
        return "GREEN"

    def is_wasted(self) -> bool:
        """오늘 기준 유통기한이 지났는지."""
        return self.days_left() < 0


# ========== 식품 관리자 ==========
class FridgeManager:
    def __init__(self, data_file: Path) -> None:
        self.data_file = data_file
        self.items: List[FoodItem] = []
        self._load()

    def _load(self) -> None:
        if not self.data_file.exists():
            self.items = []
            return
        try:
            raw = json.loads(self.data_file.read_text(encoding="utf-8"))
            self.items = [FoodItem(**row) for row in raw]
        except (json.JSONDecodeError, TypeError, ValueError):
            self.items = []

    def _save(self) -> None:
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        self.data_file.write_text(
            json.dumps([asdict(item) for item in self.items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _next_id(self) -> int:
        if not self.items:
            return 1
        return max(item.id for item in self.items) + 1

    def add(
        self,
        name: str,
        quantity: int = 1,
        purchase_date: Optional[str] = None,
        expiry_date: Optional[str] = None,
        category: Optional[str] = None,
        input_method: str = "manual",
    ) -> FoodItem:
        today = date.today().isoformat()
        pd = purchase_date or today

        # 카테고리/유통기한 자동 추정
        auto_cat, auto_days = infer_category_and_days(name)
        cat = category or auto_cat
        if not expiry_date:
            try:
                pd_date = datetime.strptime(pd, "%Y-%m-%d").date()
                expiry_date = (pd_date + timedelta(days=auto_days)).isoformat()
            except ValueError:
                expiry_date = (date.today() + timedelta(days=auto_days)).isoformat()

        item = FoodItem(
            id=self._next_id(),
            name=name,
            category=cat,
            quantity=max(1, int(quantity)),
            purchase_date=pd,
            expiry_date=expiry_date,
            input_method=input_method,
            registered_on=today,
        )
        self.items.append(item)
        self._save()
        return item

    def delete(self, item_id: int) -> bool:
        before = len(self.items)
        self.items = [it for it in self.items if it.id != item_id]
        if len(self.items) == before:
            return False
        self._save()
        return True

    def reset(self) -> None:
        self.items = []
        self._save()

    def list_all(self) -> List[FoodItem]:
        self._load()
        return sorted(self.items, key=lambda x: x.days_left())

    def list_active(self) -> List[FoodItem]:
        """유통기한이 안 지난 항목만."""
        return [it for it in self.list_all() if not it.is_wasted()]

    def list_wasted(self) -> List[FoodItem]:
        return [it for it in self.list_all() if it.is_wasted()]

    def list_by_color(self, color: str) -> List[FoodItem]:
        color = color.upper()
        return [it for it in self.list_all() if it.color_group() == color]


# ========== 내장 레시피 (Gemini 폴백) ==========
@dataclass(frozen=True)
class Recipe:
    title: str
    ingredients: List[str]
    detailed_ingredients: List[str]
    steps: List[str]
    time_minutes: int


def build_recipe_book() -> List[Recipe]:
    return [
        Recipe(
            "가지 우유 크림파스타",
            ["가지", "우유", "양파"],
            ["가지 1개", "우유 250ml", "양파 1/2개", "파스타면 120g", "소금 10g", "후추 약간", "치즈가루 2큰술", "올리브유 1큰술"],
            [
                "냄비에 물 1L를 끓이고 소금을 넣어 파스타면을 8~10분 삶는다.",
                "팬에 올리브유를 두르고 양파와 가지를 중불에서 볶는다.",
                "우유를 넣고 2~3분 끓여 소스를 만든다.",
                "삶은 면을 넣고 섞은 뒤 후추와 치즈가루로 마무리한다.",
            ],
            random.randint(18, 24),
        ),
        Recipe(
            "두부 버섯 굴소스 볶음",
            ["두부", "버섯", "양파"],
            ["두부 1모", "버섯 120g", "양파 1/2개", "굴소스 1.5큰술", "식용유 1큰술", "다진 마늘 1작은술", "후추 약간"],
            [
                "두부는 물기를 제거하고 한입 크기로 썬다.",
                "팬에 식용유를 두르고 마늘, 양파, 버섯 순으로 볶는다.",
                "두부를 넣어 겉면이 노릇해질 때까지 익힌다.",
                "굴소스를 넣고 2분간 졸인 뒤 후추로 마무리한다.",
            ],
            random.randint(14, 19),
        ),
        Recipe(
            "감자 베이컨 우유수프",
            ["감자", "베이컨", "우유"],
            ["감자 2개", "베이컨 3줄", "우유 300ml", "치즈 40g", "양파 1/3개", "버터 10g", "소금 3g"],
            [
                "감자와 양파를 잘게 썰고 베이컨도 먹기 좋게 자른다.",
                "냄비에 버터를 녹여 베이컨과 양파를 볶는다.",
                "감자와 물 200ml를 넣고 감자가 익을 때까지 끓인다.",
                "우유를 넣고 약불로 5분 더 끓인 뒤 치즈를 녹이고 간한다.",
            ],
            random.randint(20, 28),
        ),
        Recipe(
            "대파 달걀국",
            ["대파", "달걀"],
            ["대파 1/2대", "달걀 2개", "치킨스톡 1큰술", "물 700ml", "소금 약간", "후추 약간"],
            [
                "냄비에 물과 치킨스톡을 넣고 끓인다.",
                "대파를 넣고 2분간 더 끓인다.",
                "달걀물을 천천히 부어 익힌 뒤 소금과 후추로 간한다.",
            ],
            random.randint(9, 13),
        ),
        Recipe(
            "베이컨 토마토 파스타",
            ["베이컨", "토마토", "양파"],
            ["베이컨 3줄", "토마토 2개", "양파 1/2개", "파스타면 120g", "올리브유 1큰술", "소금 10g"],
            [
                "물 1L에 소금을 넣고 면을 8~10분 삶는다.",
                "팬에 올리브유를 두르고 양파와 베이컨을 볶는다.",
                "다진 토마토를 넣고 3분간 끓인다.",
                "삶은 면을 넣고 섞어 완성한다.",
            ],
            random.randint(18, 24),
        ),
        Recipe(
            "두부 채소 덮밥",
            ["두부", "당근", "양파", "대파"],
            ["두부 1모", "당근 1/3개", "양파 1/2개", "대파 1/3대", "간장 1큰술", "굴소스 1큰술", "밥 1공기"],
            [
                "두부와 채소를 작게 썬다.",
                "팬에 식용유를 두르고 대파, 양파, 당근을 볶는다.",
                "두부를 넣고 간장과 굴소스로 3분간 졸인다.",
                "따뜻한 밥 위에 올려 완성한다.",
            ],
            random.randint(16, 22),
        ),
    ]


RECIPES = build_recipe_book()


def recommend_recipes_builtin(items: List[FoodItem], top_n: int = 3) -> List[Dict]:
    """유통기한이 임박한 재료를 우선 사용하는 내장 추천."""
    # D-day별 가중치 (임박할수록 높은 점수)
    urgency_map: Dict[str, int] = {}
    for item in items:
        d = item.days_left()
        if d <= 14:
            urgency_map[item.name] = max(urgency_map.get(item.name, 0), int(100 / (max(d, 0) + 1)))

    ranked = []
    for recipe in RECIPES:
        score = 0
        overlap_count = 0
        for ing in recipe.ingredients:
            if ing in urgency_map:
                score += urgency_map[ing]
                overlap_count += 1
        ranked.append((score, overlap_count, recipe))

    ranked.sort(key=lambda x: (x[0], x[1]), reverse=True)
    top_pool = ranked[: max(top_n * 2, top_n)]
    random.shuffle(top_pool)
    picked = [x[2] for x in top_pool[:top_n]]

    results: List[Dict] = []
    fridge_names = {it.name for it in items}
    for recipe in picked:
        overlap = sorted(set(recipe.ingredients) & fridge_names)
        urgent_overlap = sorted(set(recipe.ingredients) & set(urgency_map.keys()))
        if len(urgent_overlap) >= 3:
            urgency = "높음"
        elif len(urgent_overlap) >= 1:
            urgency = "중간"
        else:
            urgency = "낮음"

        results.append({
            "title": recipe.title,
            "ingredients": recipe.ingredients,
            "detailed_ingredients": recipe.detailed_ingredients,
            "steps": recipe.steps,
            "time_minutes": recipe.time_minutes,
            "expiring_used": urgent_overlap,
            "fridge_used": overlap,
            "urgency_level": urgency,
            "source": "builtin",
        })
    return results


def run_ai_recommendation(items: List[FoodItem]) -> Tuple[List[Dict], str, str]:
    """Gemini → 실패 시 내장 폴백."""
    if HAS_GEMINI:
        try:
            results = generate_recipes_from_fridge(items, top_n=3)
            for r in results:
                r.setdefault("source", "gemini")
            return results, "Gemini AI가 레시피 3가지를 추천했어요!", "ok"
        except Exception:
            pass

    results = recommend_recipes_builtin(items, top_n=3)
    msg = "AI 연결이 원활하지 않아 내장 레시피를 추천해 드려요." if HAS_GEMINI else "내장 레시피를 추천해 드려요."
    return results, msg, "ok"


# ========== 낭비 분석 ==========
def analyze_waste(manager: FridgeManager) -> Dict:
    wasted = manager.list_wasted()
    by_category: Dict[str, int] = {c: 0 for c in CATEGORIES}
    for it in wasted:
        cat = it.category if it.category in CATEGORIES else "기타"
        by_category[cat] = by_category.get(cat, 0) + it.quantity

    total = sum(by_category.values())
    percents = {c: (by_category[c] / total * 100 if total else 0) for c in CATEGORIES}

    # 음식별 합산 TOP10
    by_item: Dict[str, Dict] = {}
    for it in wasted:
        key = normalize_name(it.name)
        if not key:
            continue
        if key not in by_item:
            by_item[key] = {"name": it.name, "category": it.category, "wasted_qty": 0}
        by_item[key]["wasted_qty"] += it.quantity

    top10 = sorted(by_item.values(), key=lambda x: (-x["wasted_qty"], x["name"]))[:10]

    # 구매 조언
    advice_templates = [
        "{name}의 구입량을 조금 줄여보는 거 어때요?",
        "{name}는 소량으로 나눠 구매해보세요.",
        "{name}는 이번 주엔 필요한 만큼만 사보는 걸 추천해요.",
        "{name}는 대용량보다 소포장 구매가 더 잘 맞을 수 있어요.",
        "{name}를 사기 전, 냉장고 재고를 먼저 확인해보세요.",
        "{name}는 자주 남으니 다른 재료로 대체해보는 것도 좋아요.",
    ]
    advice = []
    for item in top10[:3]:
        template = random.choice(advice_templates)
        advice.append(template.replace("{name}", item["name"]))

    return {
        "total_wasted": total,
        "by_category": by_category,
        "percents": percents,
        "categories": CATEGORIES,
        "top10": top10,
        "advice": advice,
        "today": date.today().isoformat(),
    }


# ========== RED 알림 정책 ==========
class RedAlertPolicy:
    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self.d1_slots = [
            ("아침 전", dt_time(hour=6, minute=30)),
            ("점심 전", dt_time(hour=11, minute=30)),
            ("저녁 전", dt_time(hour=17, minute=30)),
        ]

    def _load_sent_keys(self) -> Set[Tuple[str, int, str]]:
        if not self.state_file.exists():
            return set()
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            return {tuple(row) for row in raw}
        except (json.JSONDecodeError, ValueError):
            return set()

    def _save_sent_keys(self, keys: Set[Tuple[str, int, str]]) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        serializable = [list(row) for row in sorted(keys)]
        self.state_file.write_text(
            json.dumps(serializable, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _cleanup_today_only(self, keys: Set[Tuple[str, int, str]], today: str) -> Set[Tuple[str, int, str]]:
        return {key for key in keys if key[0] == today}

    def due_alerts(self, items: List[FoodItem]) -> List[Dict[str, str]]:
        now = datetime.now()
        today = now.date().isoformat()
        now_time = now.time()

        sent_keys = self._cleanup_today_only(self._load_sent_keys(), today)
        due = []

        for item in items:
            if item.color_group() != "RED":
                continue
            d = item.days_left()
            if d == 2:
                key = (today, item.id, "D2")
                if key not in sent_keys:
                    due.append({"title": "유통기한 D-2 알림", "body": f"{item.name}: 유통기한이 2일 남았습니다."})
                    sent_keys.add(key)
            elif d == 1:
                for slot_name, slot_time in self.d1_slots:
                    key = (today, item.id, f"D1-{slot_name}")
                    if key not in sent_keys and now_time >= slot_time:
                        due.append({"title": f"유통기한 D-1 ({slot_name})", "body": f"{item.name}: 식사 1~2시간 전 알림입니다."})
                        sent_keys.add(key)
            elif d == 0:
                key = (today, item.id, "D0")
                if key not in sent_keys:
                    due.append({"title": "유통기한 D-DAY!", "body": f"{item.name}: 오늘이 유통기한입니다."})
                    sent_keys.add(key)

        self._save_sent_keys(sent_keys)
        return due


# ========== 알림 디스패처 ==========
class NotificationDispatcher:
    def __init__(self, manager: FridgeManager, policy: RedAlertPolicy) -> None:
        self.manager = manager
        self.policy = policy
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def _send_desktop(self, title: str, body: str) -> None:
        if not HAS_PLYER:
            return
        try:
            desktop_notify.notify(
                title=title,
                message=body,
                app_name="냉장고 매니저",
                timeout=DESKTOP_ALERT_TIMEOUT_SEC,
            )
        except Exception as exc:
            print(f"[알림][Desktop] 실패: {exc}")

    def _send_telegram(self, title: str, body: str) -> None:
        if not HAS_REQUESTS or not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            return
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": f"🔔 {title}\n{body}"},
                timeout=10,
            )
        except Exception as exc:
            print(f"[알림][Telegram] 실패: {exc}")

    def _tick(self) -> None:
        items = self.manager.list_all()
        alerts = self.policy.due_alerts(items)
        for alert in alerts:
            self._send_desktop(alert["title"], alert["body"])
            self._send_telegram(alert["title"], alert["body"])
            print(f"[자동알림] {alert['title']} - {alert['body']}")

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return

        def worker() -> None:
            while not self.stop_event.is_set():
                try:
                    self._tick()
                except Exception as e:
                    print(f"[알림] tick 오류: {e}")
                self.stop_event.wait(BACKGROUND_CHECK_INTERVAL_SEC)

        self.thread = threading.Thread(target=worker, daemon=True)
        self.thread.start()
        print("[자동알림] 백그라운드 알림 서비스 시작")
        if not HAS_PLYER:
            print("[자동알림] plyer 미설치 → 데스크탑 알림 비활성")
        if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
            print("[자동알림] Telegram 미설정 → 모바일 푸시 비활성")

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=1.0)


# ========== Flask 앱 ==========
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "fridge-manager-secret-key")

manager = FridgeManager(FRIDGE_DATA_FILE)
alert_policy = RedAlertPolicy(ALERT_STATE_FILE)
dispatcher = NotificationDispatcher(manager, alert_policy)


def _safe_int(value, default: int) -> int:
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


@app.route("/")
def home():
    items = manager.list_active()
    red_items = manager.list_by_color("RED")
    results = session.get("last_results", [])
    recommended = bool(session.get("recommended_once", False))

    return render_template(
        "index.html",
        items=items,
        red_items=red_items,
        results=results if recommended else [],
        recommended=recommended,
        total_count=len(items),
        red_count=len(red_items),
    )


@app.route("/fridge")
def fridge():
    color = request.args.get("color", "ALL").upper()
    if color == "ALL":
        items = manager.list_all()
    else:
        items = manager.list_by_color(color)

    return render_template(
        "fridge.html",
        items=items,
        current_color=color,
        barcode_samples=sorted(BARCODE_MAP.items()),
    )


@app.route("/analysis")
def analysis():
    data = analyze_waste(manager)
    return render_template("analysis.html", **data)


@app.route("/recipe/<int:index>")
def recipe_detail(index: int):
    results = session.get("last_results", [])
    if index < 0 or index >= len(results):
        flash("레시피 정보를 다시 불러와 주세요.", "error")
        return redirect(url_for("home"))
    return render_template("recipe_detail.html", recipe=results[index])


@app.post("/register/barcode")
def register_barcode():
    barcode = request.form.get("barcode", "").strip()
    if not barcode:
        flash("바코드를 입력해 주세요.", "error")
        return redirect(url_for("fridge"))

    if barcode not in BARCODE_MAP:
        flash("등록되지 않은 바코드입니다. 시연용 바코드 목록을 확인해 주세요.", "error")
        return redirect(url_for("fridge"))

    name, category = BARCODE_MAP[barcode]
    quantity = _safe_int(request.form.get("quantity"), 1)
    purchase_date = request.form.get("purchase_date", "").strip() or None
    expiry_date = request.form.get("expiry_date", "").strip() or None

    item = manager.add(
        name=name,
        quantity=quantity,
        purchase_date=purchase_date,
        expiry_date=expiry_date,
        category=category,
        input_method="barcode",
    )
    flash(f"바코드 등록 완료: {item.name} {item.quantity}개 (유통기한 {item.expiry_date})", "ok")
    return redirect(url_for("fridge"))


@app.post("/register/manual")
def register_manual():
    name = request.form.get("name", "").strip()
    if not name:
        flash("식품 이름을 입력해 주세요.", "error")
        return redirect(url_for("fridge"))

    quantity = _safe_int(request.form.get("quantity"), 1)
    purchase_date = request.form.get("purchase_date", "").strip() or None
    expiry_date = request.form.get("expiry_date", "").strip() or None
    category = request.form.get("category", "").strip() or None

    item = manager.add(
        name=name,
        quantity=quantity,
        purchase_date=purchase_date,
        expiry_date=expiry_date,
        category=category,
        input_method="manual",
    )
    flash(f"수동 등록 완료: {item.name} {item.quantity}개 ({item.category}, 유통기한 {item.expiry_date})", "ok")
    return redirect(url_for("fridge"))


@app.post("/fridge/<int:item_id>/delete")
def delete_item(item_id: int):
    if manager.delete(item_id):
        flash("삭제했습니다.", "ok")
    else:
        flash("삭제할 항목을 찾을 수 없습니다.", "error")
    return redirect(url_for("fridge", color=request.args.get("color", "ALL")))


@app.post("/fridge/reset")
def reset_fridge():
    manager.reset()
    session.pop("last_results", None)
    session.pop("recommended_once", None)
    flash("냉장고 데이터를 모두 초기화했습니다.", "ok")
    return redirect(url_for("fridge"))


@app.post("/recommend")
def recommend():
    items = manager.list_active()
    if not items:
        flash("냉장고에 재료가 없습니다. 먼저 식품을 등록해 주세요.", "error")
        return redirect(url_for("fridge"))

    results, msg, category = run_ai_recommendation(items)
    session["last_results"] = results
    session["recommended_once"] = True
    flash(msg, category)
    return redirect(url_for("home"))


@app.post("/recommend/builtin")
def recommend_builtin():
    items = manager.list_active()
    if not items:
        flash("냉장고에 재료가 없습니다. 먼저 식품을 등록해 주세요.", "error")
        return redirect(url_for("fridge"))

    results = recommend_recipes_builtin(items, top_n=3)
    session["last_results"] = results
    session["recommended_once"] = True
    flash("유통기한 기반 내장 레시피 3가지를 추천했어요!", "ok")
    return redirect(url_for("home"))


@app.get("/api/alerts")
def api_alerts():
    """브라우저에서 폴링용. 실제 알림은 백그라운드 디스패처가 담당."""
    items = manager.list_all()
    return jsonify({"alerts": alert_policy.due_alerts(items)})


if __name__ == "__main__":
    # 설치 안내 문서 호환: 로딩 메시지 출력
    print()
    print("=" * 40)
    print("  냉장고 웹 매니저 (통합 버전)")
    print("=" * 40)
    if os.getenv("GEMINI_API_KEY"):
        print("[OK] GEMINI_API_KEY 로드됨")
    else:
        print("[--] GEMINI_API_KEY 없음 → 내장 레시피만 사용")
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        print("[OK] TELEGRAM 설정됨")
    else:
        print("[--] TELEGRAM 미설정 → 모바일 푸시 비활성")
    print("=" * 40)
    print()

    dispatcher.start()
    try:
        app.run(host="127.0.0.1", port=5000, debug=True, use_reloader=False, threaded=True)
    finally:
        dispatcher.stop()
