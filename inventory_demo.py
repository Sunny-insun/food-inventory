"""실행: python -m streamlit run inventory_demo.py"""
from datetime import date, timedelta
from decimal import Decimal
import ssl

import pymysql
import streamlit as st


BALANCES = """
SELECT i.inventory_id AS 재고ID, g.ingredient_name AS 식재료,
       i.purchase_date AS 구매일, i.use_by_date AS 소비기한,
       i.purchased_quantity AS 구매량,
       i.purchased_quantity - COALESCE(SUM(h.processed_quantity), 0) AS 잔여량,
       g.base_unit AS 단위
FROM inventory i
JOIN ingredient g ON g.ingredient_id = i.ingredient_id
LEFT JOIN usage_history h ON h.inventory_id = i.inventory_id
WHERE i.household_id = %s
GROUP BY i.inventory_id, g.ingredient_name, i.purchase_date, i.use_by_date,
         i.purchased_quantity, g.base_unit
ORDER BY i.use_by_date, i.inventory_id
""".strip()

HISTORY = """
SELECT h.inventory_id AS 재고ID, g.ingredient_name AS 식재료, g.base_unit AS 단위,
       h.action_type AS 구분, COALESCE(u.user_name, '탈퇴한 회원') AS 기록자,
       h.processed_quantity AS 수량, h.disposal_reason AS 폐기사유,
       h.processed_at AS 처리시각
FROM usage_history h JOIN inventory i ON i.inventory_id = h.inventory_id
JOIN ingredient g ON g.ingredient_id = i.ingredient_id
LEFT JOIN household_user u ON u.user_id = h.user_id
WHERE i.household_id = %s
ORDER BY h.processed_at DESC, h.history_id DESC
""".strip()


def connect():
    return pymysql.connect(
        host=host.strip(), port=port, database=database.strip(), user=username.strip(),
        password=password, charset="utf8mb4", ssl=ssl.create_default_context(),
        cursorclass=pymysql.cursors.DictCursor, connect_timeout=8,
        read_timeout=15, write_timeout=15, autocommit=False,
    )


def transact(operation):
    statements = []
    with connect() as db, db.cursor() as cursor:
        def run(sql, args=()):
            cursor.execute(sql, args)
            statements.append(cursor.mogrify(sql, args).strip() + ";")
            return cursor
        try:
            result = operation(run)
            db.commit()
        except Exception:
            db.rollback()
            raise
    return result, statements


def prepare(run):
    # 매 시연마다 독립 가구를 만들어 다른 팀원의 재고와 구분한다.
    uid = run("INSERT INTO household_user (user_name) VALUES (%s)", (name,)).lastrowid
    hid = run("INSERT INTO household (household_name) VALUES (%s)", (house,)).lastrowid
    run("UPDATE household_user SET household_id=%s WHERE user_id=%s", (hid, uid))
    return uid, hid


CATALOG = """SELECT ingredient_id, ingredient_name, category, base_unit
             FROM ingredient ORDER BY ingredient_name, ingredient_id"""
MEMBERS = """SELECT u.user_id, u.user_name, h.household_id, h.household_name
             FROM household_user u JOIN household h ON h.household_id=u.household_id
             ORDER BY h.household_name, u.user_name, u.user_id"""


def add_ingredient(run):
    return run("""INSERT INTO ingredient (ingredient_name,category,base_unit)
                  VALUES (%s,%s,%s)""", (ingredient_name, category, unit)).lastrowid


def purchase(run):
    run("""INSERT INTO inventory
           (household_id, ingredient_id, purchase_date, purchased_quantity, use_by_date)
           SELECT household_id, %s, %s, %s, %s FROM household_user
           WHERE user_id=%s AND household_id=%s""",
        (gid, bought, amount, expires, uid, hid))
    # INSERT ... SELECT는 미소속 사용자이면 0건이다.
    if run("SELECT ROW_COUNT() AS n").fetchone()["n"] != 1:
        raise ValueError("가구 소속을 확인하세요.")


def record(run):
    row = run("""SELECT i.purchased_quantity FROM inventory i
                 JOIN household_user u ON u.household_id=i.household_id
                 WHERE i.inventory_id=%s AND i.household_id=%s AND u.user_id=%s
                   AND i.purchase_date <= CURRENT_DATE FOR UPDATE""",
              (batch, hid, uid)).fetchone()
    if not row:
        raise ValueError("처리할 수 있는 재고가 없습니다. 소속과 구매일을 확인하세요.")
    used = run("""SELECT COALESCE(SUM(processed_quantity),0) AS used
                  FROM usage_history WHERE inventory_id=%s""", (batch,)).fetchone()["used"]
    if quantity > row["purchased_quantity"] - used:
        raise ValueError("처리수량이 현재 잔여량보다 큽니다.")
    run("""INSERT INTO usage_history
           (inventory_id,user_id,action_type,processed_quantity,disposal_reason)
           VALUES (%s,%s,%s,%s,%s)""", (batch, uid, action, quantity, reason))


def save(operation):
    result, statements = transact(operation)
    st.session_state.last_sql = statements
    return result


st.set_page_config(page_title="우리집 식재료 재고장", layout="centered")
st.title("우리집 식재료 재고장")
try:
    dbconf = st.secrets["mariadb"]
    host = dbconf["host"]
    port = int(dbconf.get("port", 3306))
    database = dbconf["database"]
    username = dbconf["username"]
    password = dbconf["password"]
except (FileNotFoundError, KeyError, ValueError):
    st.error("앱 관리자가 Secrets에 MariaDB 연결 정보를 설정해야 합니다.")
    st.stop()

target = (host, port, database, username)
if st.session_state.get("target") != target:
    st.session_state.target = target
    st.session_state.pop("demo", None)
    st.session_state.pop("last_sql", None)

try:
    if "demo" not in st.session_state:
        if not all((host.strip(), username.strip(), database.strip(), password)):
            st.info("관리자에게 MariaDB 연결 설정을 확인해 주세요.")
            st.stop()
        members, _ = transact(lambda run: run(MEMBERS).fetchall())
        mode = st.radio("시작 방법", ["기존 가구 열기", "새 가구 만들기"],
                        index=0 if members else 1, horizontal=True)
        if mode == "기존 가구 열기":
            if not members:
                st.info("등록된 가구 구성원이 없습니다. 새 가구를 만들어 주세요.")
            else:
                people = {r["user_id"]: r for r in members}
                member = st.selectbox("가구 및 기록자", list(people), format_func=lambda k:
                    f"{people[k]['household_name']} (가구 {people[k]['household_id']}) · "
                    f"{people[k]['user_name']} (회원 {k})")
                if st.button("재고 열기"):
                    st.session_state.demo = (member, people[member]["household_id"])
                    st.session_state.last_sql = []
                    st.rerun()
        else:
            with st.form("setup"):
                name = st.text_input("기록자 이름", max_chars=100).strip()
                house = st.text_input("새 가구명", max_chars=100).strip()
                start = st.form_submit_button("가구 생성하고 시작")
            if start:
                if not name or not house:
                    raise ValueError("이름과 가구명을 입력하세요.")
                st.session_state.demo = save(prepare)
                st.rerun()
        st.stop()
    uid, hid = st.session_state.demo[:2]
    st.sidebar.caption(f"현재 가구 {hid} · 기록자 {uid}")
    if st.sidebar.button("가구 다시 선택"):
        st.session_state.pop("demo")
        st.session_state.pop("last_sql", None)
        st.rerun()

    catalog, catalog_sql = transact(lambda run: run(CATALOG).fetchall())
    with st.expander("식재료 목록 및 새 식재료 등록", expanded=not catalog):
        if catalog:
            st.dataframe(catalog, hide_index=True)
        with st.form("ingredient", clear_on_submit=True):
            ingredient_name = st.text_input("새 식재료명", max_chars=100).strip()
            category = st.text_input("분류", max_chars=50).strip()
            unit = st.text_input("기준단위", placeholder="예: g, mL, 개", max_chars=10).strip()
            add = st.form_submit_button("식재료 등록")
        if add:
            if not all((ingredient_name, category, unit)):
                raise ValueError("식재료명·분류·기준단위를 입력하세요.")
            st.session_state["purchase_ingredient"] = save(add_ingredient)
            st.rerun()
    if catalog:
        ingredients = {r["ingredient_id"]: r for r in catalog}
        with st.expander("구매 등록", expanded=True):
            gid = st.selectbox("구매한 식재료", list(ingredients), key="purchase_ingredient",
                format_func=lambda k: f"{ingredients[k]['ingredient_name']} · "
                f"{ingredients[k]['category']} · {ingredients[k]['base_unit']} (ID {k})")
            with st.form("purchase"):
                amount = Decimal(str(st.number_input(f"구매량 ({ingredients[gid]['base_unit']})",
                    min_value=0.01, max_value=9999999999.99, value=1.00, step=0.01)))
                left, right = st.columns(2)
                bought = left.date_input("구매일", date.today())
                expires = right.date_input("소비기한", date.today() + timedelta(days=7))
                buy = st.form_submit_button("구매 등록")
            if buy:
                if expires < bought:
                    raise ValueError("소비기한을 구매일 이후 또는 당일로 입력하세요.")
                save(purchase)
    stocks, read_sql = transact(lambda run: run(BALANCES, (hid,)).fetchall())
    options = {r["재고ID"]: r for r in stocks if r["잔여량"] > 0}
    if options:
        batch = st.selectbox("처리할 구매 건", list(options), key="usage_batch", format_func=lambda k:
            f"{options[k]['식재료']} · {k}번 · 소비기한 {options[k]['소비기한']} · "
            f"잔여 {options[k]['잔여량']} {options[k]['단위']}")
        with st.form("usage"):
            action = st.radio("처리 유형", ["소비", "폐기"], horizontal=True)
            quantity = Decimal(str(st.number_input(f"처리량 ({options[batch]['단위']})",
                min_value=0.01, max_value=float(options[batch]['잔여량']),
                value=min(1.0, float(options[batch]['잔여량'])), step=0.01)))
            reason_text = st.text_input("폐기사유 (폐기 시 필수)", max_chars=255).strip()
            handle = st.form_submit_button("이력 기록")
        if handle:
            reason = reason_text if action == "폐기" else None
            if action == "폐기" and not reason:
                raise ValueError("폐기사유를 입력하세요.")
            save(record)
            st.rerun()
    st.subheader("구매 건별 잔여량")
    if stocks:
        st.dataframe(stocks, hide_index=True)
    else:
        st.write("이 가구에 등록된 구매 재고가 없습니다.")
    history, history_sql = transact(lambda run: run(HISTORY, (hid,)).fetchall())
    if history:
        st.subheader("소비·폐기 이력")
        st.dataframe(history, hide_index=True)
    if st.session_state.get("last_sql"):
        with st.expander("최근 등록에 실행한 SQL", expanded=True):
            st.code("\n\n".join(st.session_state.last_sql), language="sql")
    with st.expander("목록 조회에 실행한 SQL"):
        st.code("\n\n".join(catalog_sql + read_sql + history_sql), language="sql")
except (ValueError, pymysql.MySQLError, OSError) as error:
    st.error(str(error))
