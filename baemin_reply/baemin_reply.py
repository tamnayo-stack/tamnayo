"""
배민 리뷰 사장님 댓글 자동 등록 (효자오리바베큐 화성점)

규칙 (config.json 에서 바꿀 수 있음)
- 처음 주문 손님(1회 / 주문 횟수 표시 없음): 리뷰 후 14일 지나면 감사 문구
- 다시 시킨 손님(2회 이상): 리뷰 후 21일 지나면 '드실 때 되지 않으셨나요' 문구
- 29일까지만 시도 (30일 지나면 배민에서 댓글을 막음)
- 별점 5점 미만이거나 불만 단어가 있는 리뷰는 건너뛰고 '직접 확인' 목록에 표시

사용법
  python baemin_reply.py --login     처음 한 번: 브라우저가 열리면 배민에 로그인 (자동 로그인 체크)
  python baemin_reply.py             달 댓글 목록을 보여주고, y 를 누르면 등록
  python baemin_reply.py --auto      묻지 않고 바로 등록 (작업 스케줄러용)
  python baemin_reply.py --dry       목록만 보고 등록은 안 함
"""
import argparse
import csv
import json
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

HERE = Path(__file__).resolve().parent
PROFILE = HERE / "browser_profile"
LOG = HERE / "posted.csv"

COLLECT_JS = r"""
() => {
  const out = [];
  const btns = [...document.querySelectorAll('button')].filter(b => b.innerText.trim() === '사장님 댓글 등록하기');
  for (const b of btns) {
    let c = b;
    for (let i = 0; i < 15 && c; i++) { c = c.parentElement; if (c && /리뷰번호 \d+/.test(c.innerText)) break; }
    if (!c) continue;
    const t = c.innerText;
    const id = (t.match(/리뷰번호 (\d+)/) || [])[1];
    if (!id) continue;
    const d = t.match(/(\d{4})년 (\d{1,2})월 (\d{1,2})일/);
    const n = (t.match(/(\d+)회 주문 고객/) || [])[1];
    const lines = t.split('\n').map(s => s.trim()).filter(Boolean);
    const di = lines.findIndex(l => /^\d{4}년 \d{1,2}월 \d{1,2}일$/.test(l));
    const nick = di > 0 ? lines[di - 1] : '';
    const mi = lines.indexOf('주문메뉴');
    let s = lines.indexOf('(최근 6개월 누적 주문)');
    if (s < 0) s = lines.findIndex(l => /^리뷰번호/.test(l));
    const body = lines.slice(s + 1, mi >= 0 ? mi : undefined).join(' ');
    const stars = [...c.querySelectorAll('svg')].slice(0, 5)
      .filter(sv => [...sv.querySelectorAll('path')].some(p => (p.getAttribute('fill') || '').toUpperCase() === '#FFC600')).length;
    b.setAttribute('data-tamna-id', id);
    out.push({ id, date: d ? `${d[1]}-${d[2].padStart(2,'0')}-${d[3].padStart(2,'0')}` : null,
               orders: n ? +n : null, nick, body, stars });
  }
  return out;
}
"""

SCROLL_JS = r"""
() => {
  window.scrollTo(0, document.body.scrollHeight);
  document.querySelectorAll('*').forEach(e => {
    if (e.scrollHeight > e.clientHeight + 50 && /auto|scroll/.test(getComputedStyle(e).overflowY)) e.scrollTop = e.scrollHeight;
  });
  const t = document.body.innerText;
  const ds = [...t.matchAll(/(\d{4})년 (\d{1,2})월 (\d{1,2})일\n리뷰번호/g)].map(m => `${m[1]}-${m[2].padStart(2,'0')}-${m[3].padStart(2,'0')}`);
  return ds.length ? ds.sort()[0] : null;
}
"""


def load_config():
    with open(HERE / "config.json", encoding="utf-8") as f:
        return json.load(f)


def posted_ids():
    if not LOG.exists():
        return set()
    with open(LOG, encoding="utf-8-sig") as f:
        return {row["review_id"] for row in csv.DictReader(f)}


def log_posted(r, kind):
    new = not LOG.exists()
    with open(LOG, "a", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["posted_at", "review_id", "review_date", "nick", "orders", "kind"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M"), r["id"], r["date"], r["nick"], r["orders"] or "", kind])


def plan(reviews, cfg, today):
    todo, manual, later = [], [], []
    done = posted_ids()
    for r in reviews:
        if not r["date"] or r["id"] in done:
            continue
        age = (today - date.fromisoformat(r["date"])).days
        if age > cfg["last_day"]:
            continue
        repeat = (r["orders"] or 1) >= cfg["repeat"]["min_orders"]
        rule = cfg["repeat"] if repeat else cfg["first_time"]
        kind = "재주문" if repeat else "감사"
        r = {**r, "age": age, "kind": kind}
        bad_word = next((k for k in cfg["skip_keywords"] if k in r["body"]), None)
        if (r["stars"] and r["stars"] < cfg["skip_if_stars_below"]) or bad_word:
            r["reason"] = f"별점 {r['stars']}점" if r["stars"] and r["stars"] < cfg["skip_if_stars_below"] else f"'{bad_word}' 포함"
            manual.append(r)
        elif age >= rule["after_days"]:
            todo.append(r)
        else:
            r["due_in"] = rule["after_days"] - age
            later.append(r)
    todo.sort(key=lambda r: -r["age"])  # 마감 가까운 것부터
    return todo, manual, later


def open_unanswered(page, shop_id):
    page.goto(f"https://self.baemin.com/shops/{shop_id}/reviews", wait_until="domcontentloaded")
    if "biz-member.baemin.com" in page.url or "login" in page.url:
        raise SystemExit("배민 로그인이 풀렸습니다. 'python baemin_reply.py --login' 으로 다시 로그인하세요.")
    page.get_by_role("button", name=re.compile(r"^미답변")).first.click()
    page.wait_for_timeout(2000)


def collect_all(page, cfg, today):
    oldest_needed = today.toordinal() - cfg["last_day"]
    last_oldest, same = None, 0
    for _ in range(60):
        oldest = page.evaluate(SCROLL_JS)
        page.wait_for_timeout(1200)
        if oldest and date.fromisoformat(oldest).toordinal() < oldest_needed:
            break
        same = same + 1 if oldest == last_oldest else 0
        if same >= 3:
            break
        last_oldest = oldest
    return page.evaluate(f"({COLLECT_JS})()")


def post_one(page, r, text):
    btn = page.locator(f'button[data-tamna-id="{r["id"]}"]')
    if btn.count() == 0:
        page.evaluate(f"({COLLECT_JS})()")
    btn.first.scroll_into_view_if_needed()
    btn.first.click()
    page.wait_for_timeout(700)
    card = page.locator("div").filter(has_text=f"리뷰번호 {r['id']}").filter(
        has=page.get_by_role("button", name="등록", exact=True)).last
    box = card.locator("textarea").first
    box.wait_for(timeout=5000)
    prefix = box.input_value()  # 배민이 넣어주는 '닉네임님, '
    box.fill(prefix + text)
    page.wait_for_timeout(300)
    card.get_by_role("button", name="등록", exact=True).click()
    page.wait_for_timeout(1500)
    # 확인 창이 뜨면 누르기
    for name in ("확인", "등록"):
        dlg_btn = page.locator("[role=dialog] button", has_text=name)
        if dlg_btn.count() and dlg_btn.first.is_visible():
            dlg_btn.first.click()
            page.wait_for_timeout(1000)
            break
    # 등록 확인: 해당 리뷰의 '사장님 댓글 등록하기' 버튼이 사라졌는지
    page.wait_for_timeout(800)
    still = page.locator(f'button[data-tamna-id="{r["id"]}"]')
    return not (still.count() and still.first.is_visible())


def show(title, rows, extra):
    print(f"\n■ {title} ({len(rows)}건)")
    for r in rows:
        print(f"  {r['date']} ({r['age']}일 전) {r['nick'] or '-'} · {r['orders'] or 1}회 · {extra(r)} | {r['body'][:30]}")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # 윈도우 콘솔·로그 파일에서 이모지 때문에 멈추지 않게
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true")
    ap.add_argument("--auto", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()
    cfg = load_config()
    today = date.today()

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(PROFILE), headless=args.headless and not args.login,
                                                   locale="ko-KR", viewport={"width": 1400, "height": 900})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        if args.login:
            page.goto("https://self.baemin.com/")
            print("브라우저에서 배민에 로그인하세요 (자동 로그인 체크). 로그인 후 여기서 Enter 를 누르세요.")
            input()
            ctx.close()
            return

        open_unanswered(page, cfg["shop_id"])
        reviews = collect_all(page, cfg, today)
        todo, manual, later = plan(reviews, cfg, today)

        show("오늘 댓글 달 리뷰", todo, lambda r: r["kind"])
        show("직접 확인할 리뷰 (자동으로 안 담)", manual, lambda r: r["reason"])
        print(f"\n■ 아직 기다리는 리뷰: {len(later)}건")

        if args.dry or not todo:
            ctx.close()
            return
        if not args.auto:
            ans = input(f"\n위 {len(todo)}건에 댓글을 등록할까요? (y/n) ").strip().lower()
            if ans != "y":
                ctx.close()
                return

        ok = fail = 0
        for r in todo:
            text = cfg["repeat"]["text"] if r["kind"] == "재주문" else cfg["first_time"]["text"]
            try:
                if post_one(page, r, text):
                    log_posted(r, r["kind"])
                    ok += 1
                    print(f"  등록: {r['date']} {r['nick']} ({r['kind']})")
                else:
                    fail += 1
                    print(f"  확인 필요: {r['date']} {r['nick']} - 등록 후에도 버튼이 남아 있음")
            except PWTimeout:
                fail += 1
                print(f"  실패: {r['date']} {r['nick']} - 댓글 칸을 찾지 못함")
            time.sleep(2)
        print(f"\n완료: 등록 {ok}건, 실패 {fail}건")
        ctx.close()


if __name__ == "__main__":
    main()
