# -*- coding: utf-8 -*-
"""
AI 晨報模組
============
把 engine.run_analysis() 回傳的 summary_data（每檔個股的完整分析結果）
整理成精簡 JSON，交給 Gemini API，請它以「20年經驗基金經理人」的角度
生成一份中文晨報（今日盤勢 / 操作策略 / 風險 / 推薦股票 / 一句總結）。
"""

import json
import os
import time
from datetime import datetime, timedelta, timezone

import requests

GEMINI_MODEL = "gemini-2.5-flash"
GEMINI_URL = (
    f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
)


def _to_compact_record(d: dict) -> dict:
    """
    只挑晨報真正需要的欄位，避免把整份 summary_data（含大量細節）
    全部丟給 AI，浪費 token 也稀釋重點。
    """
    return {
        "股號": d.get("stock_id"),
        "名稱": d.get("company"),
        "排名": d.get("rank"),
        "收盤價": d.get("current_price"),
        "5日預測動能": d.get("pred_return"),
        "20日預測趨勢": d.get("pred_20d"),
        "AI上漲機率": d.get("up_prob"),
        "歷史波段勝率": d.get("val_hit_rate"),
        "趨勢評級": d.get("trend_stars"),
        "交易信號": d.get("signal"),
        "最終決策": d.get("final_decision"),
        "操作建議": d.get("advice"),
        "黑馬星等": d.get("horse_stars"),
        "AI信心等級": d.get("confidence_stars"),
        "風險模式": d.get("risk_regime"),
        "市場模式": d.get("market_mode"),
        "類股": d.get("sector_tag"),
        "類股熱度": d.get("sector_heat"),
        "Profit Factor": d.get("profit_factor"),
        "Expectancy": d.get("expectancy"),
    }


def build_horse_rank(summary_data: list, top_n: int = 10) -> list:
    """
    黑馬排行榜：依 horse_score 由高到低排序，取前 top_n 檔。
    對齊 engine.write_horse_rank_sheet 的邏輯（同樣是用 horse_score 排序），
    但這裡直接從 summary_data 現有欄位算，不用另外去動 engine.py。
    """
    ranked = sorted(
        summary_data,
        key=lambda d: d.get("horse_score", 0) or 0,
        reverse=True,
    )
    return [
        {
            "股號": d.get("stock_id"),
            "名稱": d.get("company"),
            "HorseScore": d.get("horse_score"),
            "黑馬星等": d.get("horse_stars"),
            "黑馬評分細項": d.get("horse_breakdown_str"),
        }
        for d in ranked[:top_n]
    ]


def build_sector_heat_ranking(summary_data: list) -> list:
    """
    類股資金輪動熱度排行：把每檔個股的 sector_tag / sector_heat 去重後，
    依熱度由高到低排序，呈現「目前資金往哪個類股集中」。
    """
    heat_map = {}
    for d in summary_data:
        tag = d.get("sector_tag")
        heat = d.get("sector_heat")
        if tag and heat is not None and tag not in heat_map:
            heat_map[tag] = heat

    ranked = sorted(heat_map.items(), key=lambda kv: kv[1], reverse=True)
    return [{"類股": tag, "熱度分數(0-100)": heat} for tag, heat in ranked]


def build_market_overview_prompt(market_snapshot: dict, news_headlines: dict) -> str:
    """
    只組「市場總覽」的 Prompt（今天盤勢 + 國際新聞觀察），跟個股/類股資料無關。
    這部分只會呼叫一次 Gemini，不管你同時分析幾個類股，都共用同一份市場總覽，
    避免每個類股各自生成一次「今天盤勢」造成內容重複。
    """
    market_json = json.dumps(market_snapshot or {}, ensure_ascii=False, indent=None)
    news_json = json.dumps(news_headlines or {}, ensure_ascii=False, indent=None)
    now_dt = datetime.now(timezone(timedelta(hours=8)))
    now_tw = now_dt.strftime("%Y-%m-%d %H:%M")
    minutes = now_dt.hour * 60 + now_dt.minute
    is_weekday = now_dt.weekday() < 5  # 週一至週五（未扣除國定假日）

    if is_weekday and minutes >= 13 * 60 + 30:
        # 收盤後觸發（例如盤後用 LINE 傳「晨報」）：台股數字是今日收盤
        context_line = "台股今日已收盤（13:30 收盤），這是一份盤後報告。"
        snapshot_line = "台股數字是今日的收盤，美股與國際指標是最近一個交易時段的收盤。"
        section_instruction = "先以「今日」描述台股收盤表現（例如「台股今日收在…」），再綜合美股/國際指標（VIX、美元指數、美債殖利率等），簡短說明今日盤勢重點、國際連動與下一個交易日關注。絕對不要寫「今日開盤」「開盤前」等開盤前的說法，也不要把今日收盤寫成前一交易日。"
        date_rule = "已收盤的台股數字稱「今日收盤」，「開盤前/今日開盤」等說法一律不要出現；下一個交易日的觀察才用「明日/下一個交易日」。"
    elif is_weekday and minutes >= 9 * 60:
        # 盤中觸發：數字是最近可得的快照，不要假裝是收盤或開盤前
        context_line = "台股正在盤中交易（09:00 開盤、13:30 收盤），這是一份盤中報告。"
        snapshot_line = "台股數字是盤中最近可得的快照（不是收盤結果），美股與國際指標是最近一個交易時段的收盤。"
        section_instruction = "先描述台股目前盤中表現（例如「台股盤中來到…」），再綜合美股/國際指標（VIX、美元指數、美債殖利率等），簡短說明盤中氛圍、國際連動與今日關注。絕對不要把盤中快照寫成「今日收在」等收盤結果，也不要用「開盤前」的說法。"
        date_rule = "盤中數字稱「盤中/目前」，不要稱「收盤」；「今天/今日」只能用於盤中觀察與今日關注。"
    elif not is_weekday:
        # 週末：台股不開盤，數字是前一交易日收盤，關注下一個交易日
        context_line = "今天是週末，台股不開盤，這是一份週末報告。"
        snapshot_line = "台股數字是前一交易日的收盤，美股與國際指標是最近一個交易時段的收盤，都不是今天的盤中或收盤結果。"
        section_instruction = "先以「前一交易日」描述台股收盤表現（例如「台股前一交易日收在…」），再綜合美股/國際指標（VIX、美元指數、美債殖利率等），簡短說明國際連動與下一個交易日關注。絕對不要寫「今日開盤」「今日盤面」「開盤前夕」等今天台股有開盤的說法，也不要把前一交易日的收盤寫成「今日收在」。"
        date_rule = "已收盤的數字一律稱「前一交易日」或「最近一個交易日」；「今天/今日」不要用於台股盤勢，後續觀察稱「下一個交易日」。"
    else:
        # 開盤前（清晨排程）：台股數字是前一交易日收盤
        context_line = "台股尚未開盤（09:00 開盤），這是一份開盤前晨報。"
        snapshot_line = "台股數字是前一交易日的收盤，美股與國際指標是最近一個交易時段的收盤，都不是今天的盤中或收盤結果。"
        section_instruction = "先以「前一交易日」描述台股收盤表現（例如「台股前一交易日收在…」），再綜合美股/國際指標（VIX、美元指數、美債殖利率等），簡短說明今天開盤前的市場氛圍、國際連動與今日關注。絕對不要把前一交易日的收盤寫成「今日收在」「今日重挫」「今日大漲」等今天已經發生的結果。"
        date_rule = "已收盤的數字一律稱「前一交易日」或「最近一個交易日」，「今天/今日」只能用於開盤前觀察與今日關注。"

    return f"""你是一位擁有20年以上經驗的基金經理人，專精台股波段操作。

現在是台灣時間 {now_tw}，{context_line}

以下是「最近一個交易日收盤的大盤/美股/國際市場快照」（收盤價與漲跌幅）：{snapshot_line}

{market_json}

以下是「近 24 小時相關新聞標題」（依關鍵字分組，可能不完整，僅供參考方向）：

{news_json}

請根據以上資料，撰寫繁體中文的市場總覽，內容包含以下兩個部分，請用 Markdown 標題分段：

## 今天盤勢
{section_instruction}

## 國際新聞觀察
從新聞標題中挑出 2-3 則可能影響台股的重點，用自己的話簡短說明（如果新聞資料是空的，
這段可以寫「近一日無重大相關新聞」，不要編造內容）。

注意：
- 日期用詞要精確：{date_rule}
- 語氣專業、精簡，避免空泛的廢話。
- 新聞資料可能不完整或抓取失敗，若資料為空請誠實說明，不要編造內容。
- 直接輸出內容本身，不要加開場白。
"""


def build_category_prompt(summary_data: list, tab_name: str) -> str:
    """
    組「類股專屬」的 Prompt，只包含跟這個類股資料有關的分析章節，
    不重複生成「今天盤勢」「國際新聞觀察」（那兩段由 build_market_overview_prompt 統一生成一次）。
    """
    compact = [_to_compact_record(d) for d in summary_data]
    data_json = json.dumps(compact, ensure_ascii=False, indent=None)

    horse_rank = build_horse_rank(summary_data)
    horse_json = json.dumps(horse_rank, ensure_ascii=False, indent=None)

    sector_heat = build_sector_heat_ranking(summary_data)
    sector_json = json.dumps(sector_heat, ensure_ascii=False, indent=None)

    return f"""你是一位擁有20年以上經驗的基金經理人，專精台股波段操作。

以下是今天「{tab_name}」量化分析引擎產出的個股數據（JSON 格式，已按綜合排名排序）：

{data_json}

以下是「黑馬排行榜」（依 HorseScore 由高到低排序，分數越高代表爆發力訊號越強，
例如 BB 波動壓縮到位、爆量突破、法人資金進場等，屬於獨立於 AI 分數之外的短線黑馬評分機制）：

{horse_json}

以下是「類股資金輪動熱度排行」（0~100分，分數越高代表資金越集中在該類股，
分數 < 35 通常代表資金退潮警示）：

{sector_json}

請根據以上三份資料，針對「{tab_name}」撰寫繁體中文分析，內容包含以下六個部分，請用 Markdown 標題分段：

## 今日操作策略
根據整體訊號分佈（強力買入/買入/觀察/減碼/觀望的比例），給出今天大方向的操作建議。

## 類股輪動觀察
根據「類股資金輪動熱度排行」，指出目前資金集中在哪些類股、哪些類股熱度偏低（資金退潮警示），
對操作策略有什麼影響（例如追高哪些類股風險較高、哪些類股可以留意進場）。

## 黑馬股觀察
從「黑馬排行榜」中，挑出 2-3 檔 HorseScore 較高、值得留意的短線黑馬候選股，說明評分細項透露出的訊號重點
（例如爆量、壓縮蓄勢、法人進場等），並提醒黑馬評分是短線爆發力訊號，不等於 AI 對趨勢方向的信心。

## 風險提醒
指出目前風險模式、有沒有需要特別留意的警示（例如風險模式轉為警戒、高風險或崩盤，或某些個股訊號互相矛盾）。

## 推薦股票
從個股數據中選出 3-5 檔最值得留意的個股，可以參考類股熱度與黑馬排行的結果交叉比對，
說明理由（不要只是複製建議欄位，要用自己的話統整重點）。

## 一句總結
用一句話總結「{tab_name}」今天整體策略方向。

注意：
- 語氣專業、精簡，避免空泛的廢話。
- 這份資料是量化模型的輸出，不是投資建議，你的角色是「協助解讀數據」，不需要加免責聲明章節，但可以在措辭上保持適度保守。
- 直接輸出內容本身，不要加開場白（例如「好的，以下是今天的分析」）。
"""


def extract_section(md_text: str, heading: str) -> str:
    """
    從晨報 Markdown 文字中，擷取指定 "## 標題" 底下的內容，直到下一個 "##" 或結尾為止。
    給 dashboard.py / line_notify.py 共用，避免重複解析邏輯。
    """
    lines = md_text.split("\n")
    capture = False
    collected = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            if capture:
                break
            if stripped[3:].strip() == heading:
                capture = True
                continue
        elif capture:
            collected.append(line)
    return "\n".join(collected).strip()


def markdown_to_html(md_text: str) -> str:
    """
    非常簡易的 Markdown → HTML 轉換，只處理晨報會用到的樣式（## 標題、純文字段落）。
    main.py（Email 內文）跟 dashboard.py（網頁卡片）共用這一份，避免各自維護不同邏輯。
    """
    lines = md_text.strip().split("\n")
    html_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            html_lines.append(f"<h3>{stripped[3:]}</h3>")
        elif stripped.startswith("# "):
            html_lines.append(f"<h2>{stripped[2:]}</h2>")
        elif stripped == "":
            html_lines.append("<br>")
        else:
            html_lines.append(f"<p>{stripped}</p>")
    return "\n".join(html_lines)


def call_gemini(prompt: str, api_key: str, required_headings: list | None = None) -> str:
    """呼叫 Gemini API，回傳生成的文字內容。暫時性錯誤（429/5xx/連線問題）自動重試，最多 3 次。"""
    best = ""
    last_reason = ""
    for attempt in range(3):
        try:
            resp = requests.post(
                GEMINI_URL,
                params={"key": api_key},
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "maxOutputTokens": 8192,
                        "thinkingConfig": {"thinkingBudget": 1024},
                    },
                },
                timeout=120,
            )
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                wait = 5 * (attempt + 1)
                print(f"⚠ Gemini 回傳 {resp.status_code}，{wait} 秒後重試（第 {attempt + 2}/3 次）")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            data = resp.json()
        except requests.RequestException:
            if attempt < 2:
                wait = 5 * (attempt + 1)
                print(f"⚠ Gemini 連線失敗，{wait} 秒後重試（第 {attempt + 2}/3 次）")
                time.sleep(wait)
                continue
            if best:
                print(f"⚠ Gemini 連線失敗且重試用盡，回傳先前取得的最佳內容（{last_reason}）")
                return best
            raise

        try:
            candidate = data["candidates"][0]
            parts = candidate["content"]["parts"]
            text = "".join(part.get("text", "") for part in parts).strip()
            finish_reason = candidate.get("finishReason", "")
        except (KeyError, IndexError, TypeError) as e:
            raise RuntimeError(f"Gemini 回傳格式異常，無法解析內容: {data}") from e

        missing = [h for h in (required_headings or []) if f"## {h}" not in text]
        if finish_reason in ("", "STOP") and not missing and text:
            return text
        if len(text) > len(best):
            best = text
        last_reason = f"finishReason={finish_reason or '（無）'}，缺章節：{missing if missing else '無'}"
        if attempt < 2:
            print(f"⚠ Gemini 生成不完整（{last_reason}），3 秒後重試（第 {attempt + 2}/3 次）")
            time.sleep(3)
            continue

    print(f"⚠ Gemini 生成仍不完整（{last_reason}），回傳最佳內容")
    return best


def build_portfolio_prompt(merged_holdings: list, news_headlines: dict) -> str:
    """
    組出「持股操作建議」的 Prompt。跟一般類股分析不同的地方是：
    這裡每一檔股票都帶著使用者自己的「買入成本」與「未實現損益」，
    AI 給建議時要把持有成本、現有部位風險考慮進去（獲利豐厚 vs 已經套牢，風控邏輯不一樣）。
    """
    compact = []
    for h in merged_holdings:
        if not h.get("matched"):
            compact.append({
                "股號": h["stock_id"],
                "名稱": h.get("company"),
                "買入價": h.get("buy_price"),
                "狀態": "本次分析未涵蓋此股票（可能流動性不足被引擎篩掉，或資料下載失敗）",
            })
            continue
        compact.append({
            "股號": h["stock_id"],
            "名稱": h.get("company"),
            "買入價": h.get("buy_price"),
            "目前收盤": h.get("current_price"),
            "未實現損益%": h.get("unrealized_pnl_pct"),
            "AI上漲機率": h.get("up_prob"),
            "歷史波段勝率": h.get("val_hit_rate"),
            "交易信號": h.get("signal"),
            "最終決策": h.get("final_decision"),
            "操作建議": h.get("advice"),
            "黑馬星等": h.get("horse_stars"),
            "風險模式": h.get("risk_regime"),
            "市場模式": h.get("market_mode"),
        })

    data_json = json.dumps(compact, ensure_ascii=False, indent=None)
    news_json = json.dumps(news_headlines or {}, ensure_ascii=False, indent=None)

    return f"""你是一位擁有20年以上經驗的基金經理人，正在協助使用者管理他「目前實際持有」的股票部位。

以下是使用者持有的股票清單，包含買入成本、目前量化分析結果、未實現損益：

{data_json}

以下是「今日相關新聞標題」（可能不完整，僅供參考方向）：

{news_json}

請針對每一檔持股，撰寫繁體中文的「今日操作建議」，用 Markdown 格式，
每一檔股票各自一個小節，標題格式為 "### 股號 名稱"，內容包含：

- **目前狀況**：一句話說明目前損益與量化訊號（例如「已獲利15%，AI訊號轉為觀察」或「虧損8%，訊號偏空」）
- **今日建議**：明確給出「加碼／續抱／減碼／停利／停損／觀望」其中一種傾向，並說明理由。
  理由要結合量化訊號、新聞背景，以及使用者目前的持有成本與損益狀況
  （例如已經套牢時的風控考量，跟已經有相當獲利時的停利考量不一樣）。
- 如果該股票標示「本次分析未涵蓋」，就誠實說明沒有本次的量化數據可以參考，
  只能給出非常概略、保守的提醒，不要編造任何數據。

全部持股都寫完後，最後加一段 "## 持股總結"，簡短總結整體持股的風險狀況
（例如整體是獲利還是虧損、有沒有需要優先處理的部位）。

注意：
- 這是協助解讀數據與新聞，不是正式投資建議，語氣可以專業但保守。
- 直接輸出內容本身，不要加開場白。
"""


def generate_portfolio_briefing(merged_holdings: list, news_headlines: dict | None = None) -> str:
    """對外進入點：輸入合併後的持股資料 + 新聞，回傳持股操作建議 Markdown 文字。"""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("找不到環境變數 GEMINI_API_KEY，請確認 GitHub Secrets 有設定。")

    if not merged_holdings:
        return "⚠️ 沒有讀到任何持股資料。"

    prompt = build_portfolio_prompt(merged_holdings, news_headlines or {})
    return call_gemini(prompt, api_key)


def generate_market_overview(market_snapshot: dict | None, news_headlines: dict | None) -> str:
    """
    生成「市場總覽」（今天盤勢 + 國際新聞觀察），不管要分析幾個類股，這個只呼叫一次 Gemini。
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("找不到環境變數 GEMINI_API_KEY，請確認 GitHub Secrets 有設定。")

    prompt = build_market_overview_prompt(market_snapshot or {}, news_headlines or {})
    return call_gemini(prompt, api_key, required_headings=["今天盤勢", "國際新聞觀察"])


def generate_category_briefing(summary_data: list, tab_name: str) -> str:
    """
    生成「類股專屬」內容（操作策略/類股輪動/黑馬觀察/風險提醒/推薦股票/一句總結），
    每個類股各自呼叫一次 Gemini，但不包含市場總覽（避免重複）。
    """
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("找不到環境變數 GEMINI_API_KEY，請確認 GitHub Secrets 有設定。")

    if not summary_data:
        return "⚠️ 今日沒有任何個股通過篩選，無法生成晨報。"

    prompt = build_category_prompt(summary_data, tab_name)
    return call_gemini(prompt, api_key, required_headings=["今日操作策略", "類股輪動觀察", "黑馬股觀察", "風險提醒", "推薦股票", "一句總結"])
