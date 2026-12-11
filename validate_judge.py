#!/usr/bin/env python3
"""出荷前検証: タイトルでラインが分かる出品を画像判定に通して、正解率を測る。

計画 C-4 の「出荷前検証」。**「高」の適合率 ≥95% が合格条件**で、
不合格なら しきい値・候補数・モデルを調整して再検証する（2回落ちたら出荷しない）。

    python3 -I validate_judge.py --n 100 --model sonnet --seed 1

実行には Gemini API キー（secrets/gemini_api_key.txt）が要る。無ければ何もせず exit 2。
判定は mode='validate' で保存するので、公開 data.json には出ない（auto 行と混ざらない）。
"""
import argparse
import json
import os
import secrets
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import collector  # noqa: E402
import image_judge  # noqa: E402

REPORT_DIR = os.path.join(BASE_DIR, "reports")
# auto（日々の判定）とは別の財布。検証で日次予算を食い潰さない
BUDGET_PATH = os.path.join(BASE_DIR, "state", "validate_budget.json")
PASS_PRECISION = 0.95
MIN_COMPLETED_RATIO = 0.80   # 要求件数のうち、これだけ評価が完了していること
MIN_COMPLETED = 50           # 最低でもこの件数は評価できていること
MAX_ERROR_RATE = 0.20        # エラー率がこれを超えたら結果を信用しない
MAX_EXAMPLES = 20


def collect_rows(conn, run_id):
    """この実行で保存した行だけを集計する（過去の検証結果と混ぜない）"""
    cur = conn.execute(
        "SELECT id, title_line, final_line, final_tier, ai_conf, ai_line, "
        "       gemini_line, gemini_conf, gemini_is_tiffany, gemini_model, "
        "       ai_json, status, error, error_detail FROM image_judgements "
        "WHERE mode='validate' AND run_id = ? ORDER BY judged_at", (run_id,))
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        ai = {}
        try:
            ai = json.loads(r.get("ai_json") or "{}") or {}
        except ValueError:
            ai = {}
        r["refs"] = int(ai.get("refs") or 0)
        r["capped_reason"] = ai.get("capped_reason")
        # 見本0枚で「高」→「中」に落とした行は、落とす前の tier も見る（判断材料）
        r["tier_before_cap"] = ("high" if r["capped_reason"] == "no_reference_images"
                                else r["final_tier"])
    return rows


def gemini_stats(rows):
    """Gemini（第2票）の内訳。

    voted      : 票を投げられた件数（行に gemini_line が入っている）
    agreed     : 主票と同じ family を指した件数
    disagreed  : 違う family を指した件数
    abstained  : "none"（＝どれでもない）と答えた件数
    low_conf   : 票はあるが確信が GEMINI_CONF_MIN 未満で「高」に効かなかった件数
    models     : 使ったモデルごとの件数（flash-lite が出ていれば 429 で落ちた日）
    switched   : 軽いモデルへ切り替わった件数
    exhausted  : 無料枠切れで中断した件数
    """
    voted = [r for r in rows if r.get("gemini_line")]
    agreed, disagreed, abstained, low_conf = [], [], [], []
    for r in voted:
        if r.get("gemini_line") == "none":
            abstained.append(r)
            continue
        g_fam = image_judge.family_of_line(r.get("gemini_line"))
        a_fam = image_judge.family_of_line(r.get("ai_line"))
        if g_fam is not None and g_fam == a_fam:
            agreed.append(r)
            if int(r.get("gemini_conf") or 0) < image_judge.GEMINI_CONF_MIN:
                low_conf.append(r)
        else:
            disagreed.append(r)
    models = {}
    for r in voted:
        name = r.get("gemini_model") or "—"
        models[name] = models.get(name, 0) + 1
    return {"voted": len(voted), "agreed": len(agreed), "disagreed": len(disagreed),
            "abstained": len(abstained), "low_conf": len(low_conf), "models": models,
            "switched": models.get(image_judge.GEMINI_FALLBACK_MODEL, 0),
            "exhausted": len([r for r in rows if r.get("status") == "exhausted"])}


def _precision(rows):
    hit = [r for r in rows if r["final_line"] and r["final_line"] == r["title_line"]]
    return ((len(hit) / len(rows)) if rows else None), hit


def summarize(rows):
    ok = [r for r in rows if r["status"] == "ok"]
    tiers = {}
    for r in ok:
        tiers[r["final_tier"] or "none"] = tiers.get(r["final_tier"] or "none", 0) + 1
    high = [r for r in ok if r["final_tier"] == "high"]
    precision, high_ok = _precision(high)
    recall = (len(high_ok) / len(ok)) if ok else 0.0
    wrong = [r for r in ok
             if r["final_tier"] in ("high", "mid") and r["final_line"] != r["title_line"]]
    # 見本画像の枚数分布と、見本0枚で降格した件数（REQUIRE_REFS_FOR_HIGH の影響を見る）
    refs_hist = {}
    for r in ok:
        refs_hist[r["refs"]] = refs_hist.get(r["refs"], 0) + 1
    capped = [r for r in ok if r["capped_reason"] == "no_reference_images"]
    pre_high = [r for r in ok if r["tier_before_cap"] == "high"]
    pre_precision, _ = _precision(pre_high)
    return {"rows": rows, "ok": ok, "tiers": tiers, "high": high, "high_ok": high_ok,
            "precision": precision, "recall": recall, "wrong": wrong,
            "refs_hist": refs_hist, "capped": capped, "pre_high": pre_high,
            "pre_precision": pre_precision, "gemini": gemini_stats(rows),
            "errors": [r for r in rows if r["status"] != "ok"]}


def verdict(s, requested):
    """(判定, 理由) を返す。

    適合率だけで決めない。母数が足りない／エラーだらけの実行は「判定不能」にする
    （1件だけ正解して99件失敗した実行を"合格"と読み違えないため）。
    """
    done = len(s["ok"])
    total = len(s["rows"])
    err_rate = (len(s["errors"]) / total) if total else 0.0
    if done < MIN_COMPLETED:
        return "判定不能", "評価完了が %d 件（最低 %d 件）" % (done, MIN_COMPLETED)
    if requested and done < requested * MIN_COMPLETED_RATIO:
        return "判定不能", "評価完了が要求 %d 件の %.0f%%（最低 %.0f%%）" % (
            requested, done / requested * 100, MIN_COMPLETED_RATIO * 100)
    if err_rate > MAX_ERROR_RATE:
        return "判定不能", "エラー率 %.0f%%（上限 %.0f%%）" % (
            err_rate * 100, MAX_ERROR_RATE * 100)
    if s["precision"] is None:
        return "判定不能", "「高」が0件（適合率を測れない）"
    if s["precision"] >= PASS_PRECISION:
        return "合格", ""
    return "不合格", "「高」の適合率 %.1f%%（合格 %.0f%%）" % (
        s["precision"] * 100, PASS_PRECISION * 100)


def render_report(s, meta):
    p = s["precision"]
    g = s.get("gemini") or gemini_stats(s["rows"])
    judge, why = verdict(s, int(meta.get("requested") or 0))
    passed = judge == "合格"
    engine, requested_model = image_judge.split_ai_model(meta["model"])
    primary_label = "Codex主票" if engine == "codex" else "Claude主票"
    observed = set()
    for row in s["rows"]:
        try:
            value = json.loads(row.get("ai_json") or "{}").get("model_observed")
        except (AttributeError, TypeError, ValueError):
            value = None
        if value:
            observed.add(str(value))
    observed_model = ", ".join(sorted(observed)) if observed else "未観測"
    out = [
        "# 画像判定 出荷前検証 %s" % meta["ts"],
        "",
        "- 対象: mode=validate（タイトルでラインが分かる出品のみ・公開には出ない）",
        "- モデル: %s / seed: %s / ルール: %s / run_id: %s" % (
            meta["model"], meta["seed"], image_judge.RULE_VERSION, meta["run_id"]),
        "- 主票経路: %s / model_requested: %s / model_observed: %s" % (
            primary_label, requested_model, observed_model),
        "- 件数: 判定成功 %d 件 / 失敗 %d 件" % (len(s["ok"]), len(s["errors"])),
        "",
        "## 結果",
        "",
        "| 指標 | 値 |",
        "|---|---|",
        "| 「高」の件数 | %d |" % len(s["high"]),
        "| 「高」の適合率 | %s |" % ("%.1f%%" % (p * 100) if p is not None else "—（高が0件）"),
        "| 全体の再現率（高かつ正解 / 判定成功） | %.1f%% |" % (s["recall"] * 100),
        "| 合格条件 | 適合率 ≥%.0f%% かつ 評価完了 ≥%d件 かつ 要求の%.0f%%以上 "
        "かつ エラー率 ≤%.0f%% |" % (PASS_PRECISION * 100, MIN_COMPLETED,
                                     MIN_COMPLETED_RATIO * 100, MAX_ERROR_RATE * 100),
        "| 判定 | **%s**%s |" % (judge, ("（%s）" % why) if why else ""),
        "",
        "### 見本画像（REQUIRE_REFS_FOR_HIGH=%s）" % image_judge.REQUIRE_REFS_FOR_HIGH,
        "",
        "- 見本枚数の分布: %s" % (", ".join(
            "%d枚=%d件" % (k, v) for k, v in sorted(s["refs_hist"].items())) or "—"),
        "- 見本0枚で「高」→「中」に落とした件数: %d" % len(s["capped"]),
        "- 降格前の「高」: %d件 / 適合率 %s" % (
            len(s["pre_high"]),
            "—" if s["pre_precision"] is None else "%.1f%%" % (s["pre_precision"] * 100)),
        "- ※見本画像が0枚のままだと「高」は出ない。web/img/soba/<id>.jpg を置けば解消する。",
        "",
        "### Gemini（第2票・無料枠）",
        "",
        "- 票あり: %d件（%s と一致 %d / 不一致 %d / none %d）" % (
            g["voted"], primary_label, g["agreed"], g["disagreed"], g["abstained"]),
        "- 一致したが確信 %d 未満で「高」に効かなかった: %d件" % (
            image_judge.GEMINI_CONF_MIN, g["low_conf"]),
        "- 使ったモデル: %s" % (", ".join(
            "%s=%d件" % (k, v) for k, v in sorted(g["models"].items())) or "—"),
        "- 軽いモデル(%s)へ切り替わった件数: %d / 無料枠切れで中断: %d件" % (
            image_judge.GEMINI_FALLBACK_MODEL, g["switched"], g["exhausted"]),
        "- この実行でのモデル切替: %s回 / 最後に使ったモデル: %s" % (
            meta.get("switches", "—"), meta.get("gemini_model") or "—"),
        "",
        "### 正解ラベル",
        "",
        "- カテゴリ語と矛盾してラベルを決められず**母集団から外した件数**: %s" % (
            meta.get("ambiguous", "—")),
        "- ※例「シグネチャークロス イヤリング」は耳物の族が無いため除外する"
        "（誤った正解で適合率を測らないため）。",
        "",
        "### tier の内訳",
        "",
    ]
    for tier in ("high", "mid", "conflict", "none"):
        out.append("- %s: %d件" % (tier, s["tiers"].get(tier, 0)))
    out += ["", "## 誤判定の例（最大%d件）" % MAX_EXAMPLES, "",
            "| id | tier | 正解(title family) | 判定(final) | ai_line | ai_conf "
            "| gemini_line | gemini_conf |",
            "|---|---|---|---|---|---|---|---|"]
    for r in s["wrong"][:MAX_EXAMPLES]:
        out.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
            r["id"], r["final_tier"], r["title_line"], r["final_line"],
            r["ai_line"], r["ai_conf"], r.get("gemini_line"), r.get("gemini_conf")))
    if not s["wrong"]:
        out.append("| （なし） | | | | | | | |")
    if s["errors"]:
        out += ["", "## 失敗した件（最大%d件）" % MAX_EXAMPLES, ""]
        for r in s["errors"][:MAX_EXAMPLES]:
            out.append("- %s: %s" % (r["id"], (r["error"] or "")[:120]))
            if r.get("error_detail"):
                out.append("  - 診断（伏字済み）: %s" %
                           image_judge.redact_codex_text(r["error_detail"]))
    out += ["", "## 次アクション", "",
            "- 合格なら しきい値（%d/%d）と候補数のまま出荷する。"
            % (image_judge.CONF_HIGH, image_judge.CONF_MID),
            "- 不合格なら しきい値（主票 %d / Gemini %d）・候補数・モデルを1つずつ変えて再検証する。"
            % (image_judge.CONF_HIGH, image_judge.GEMINI_CONF_MIN),
            "- 2回不合格なら出荷しない（計画 C-4）。", ""]
    return "\n".join(out), passed


def main(argv=None):
    ap = argparse.ArgumentParser(description="画像判定の出荷前検証")
    ap.add_argument("--n", type=int, default=100, help="検証する件数")
    ap.add_argument("--model", default=image_judge.DEFAULT_MODEL)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--seconds", type=int, default=0, help="上限秒（既定は n×90 秒）")
    a = ap.parse_args(argv)
    summary = {}

    if not image_judge.read_api_key():
        print("Gemini API キーがありません（%s）。配置してから実行してください。"
              % image_judge.SECRET_PATH, file=sys.stderr)
        return 2

    collector.init_db()
    conn = collector.get_db()
    try:
        image_judge.init_tables(conn)
        run_id = "val-%s" % secrets.token_hex(4)
        summary = image_judge.run(
            conn, max_items=a.n, max_seconds=(a.seconds or a.n * 90),
            daily_cap=max(a.n, image_judge.DEFAULT_DAILY_CAP),
            mode="validate", model=a.model, seed=a.seed, run_id=run_id,
            paths={"budget": BUDGET_PATH})
        rows = collect_rows(conn, run_id)
    finally:
        conn.close()

    s = summarize(rows)
    ts = image_judge._now().strftime("%Y%m%d-%H%M%S")
    text, passed = render_report(s, {"ts": ts, "model": a.model, "seed": a.seed,
                                     "run_id": run_id, "requested": a.n,
                                     "ambiguous": summary.get("ambiguous_excluded", 0),
                                     "switches": summary.get("model_switches", 0),
                                     "gemini_model": summary.get("gemini_model", "")})
    judge, why = verdict(s, a.n)
    os.makedirs(REPORT_DIR, exist_ok=True)
    path = os.path.join(REPORT_DIR, "judge_validation_%s.md" % ts)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)
    print(path)
    print("評価完了 %d件 / 「高」%d件 / 適合率 %s / %s%s"
          % (len(s["ok"]), len(s["high"]),
             "—" if s["precision"] is None else "%.1f%%" % (s["precision"] * 100),
             judge, ("（%s）" % why) if why else ""))
    if judge == "合格":
        return 0
    return 3 if judge == "判定不能" else 1     # 3=判定不能（不合格ではない）


if __name__ == "__main__":
    sys.exit(main())
