# ==========================================================
# 【GitHub Actions用】3エリア巡回システム (JKS本体同時書き込み版)
# 改修内容:
# 1. 予約管理メイン(旧CarData_Ryu) と JKS本体(16HYziQ...) への同時同期機能
# 2. 新設ステーション対応(inspectionlogにない場合は未登録として送信) → 8.により廃止
# 3. エリア抽象化(大和・海老名のみ対象)
# 4. ★プレート正規化追加: TMAページのタイトル表記(伝統的なスペース区切り
#    ナンバー表示)をそのまま取り込まないよう、スクレイピング入口で
#    全角/半角スペース・ゼロ幅相当の空白類を除去する正規化を追加
# 5. ★スクレイピング/書き込み 2段ジョブ分割対応:
#    STAGE=scrape でスクレイピングのみ実行しcollected_data.jsonへ保存
#    STAGE=write  でJSON読込→シート書き込みのみ実行（リトライ対象はこちらのみ）
#    STAGE未指定(all)は従来通り一括実行（ローカル動作確認用）
# 6. ★書き込みリトライ発生時のDiscord通知を追加（label付き）。
#    5回とも失敗した場合は専用の「上限到達」通知のみ送信し、
#    従来の「重大なエラー」通知とは重複させない
# 7. ★ステーション名の紛らわしい文字対策:
#    見た目が英字と同じキリル文字・ギリシャ文字（例: キリル文字の「М」）や
#    ゼロ幅文字が混入しても一致判定できるよう、ステーション名の正規化で
#    英字への置換・ゼロ幅文字の除去を行う（GAS側normalizeKey_と同じ考え方）
# 8. ★担当ステーション基準の取得（2026-12-14）:
#    担当はステーション単位で、inspectionlog(本部リスト)に存在するステーションが担当。
#    force_allを含む全モードで、inspectionlogに存在するステーションだけを取得する。
#    inspectionlogに無いステーションは担当外として取得しない（2.の新設扱いは廃止）。
#    force_allはステータス(checked等)による絞り込みのみ行わない
# ==========================================================
import sys
import os
import re
import json
import pandas as pd
import gspread
import unicodedata
import urllib.request
from time import sleep
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup

# エリアフィルタリング設定
TARGET_AREA = os.environ.get('TARGET_AREA', 'all').lower()
print(f"\n[エリア指定] {TARGET_AREA}")

# STAGE: 'scrape'=収集のみ, 'write'=書き込みのみ, 'all'=一括（未指定時のデフォルト、ローカル確認用）
STAGE = os.environ.get('STAGE', 'all').lower()
NEEDS_SCRAPE = STAGE in ('scrape', 'all')
NEEDS_WRITE = STAGE in ('write', 'all')
COLLECTED_DATA_FILE = "collected_data.json"

# Seleniumはscrape段階でのみ必要
if NEEDS_SCRAPE:
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service
    from webdriver_manager.chrome import ChromeDriverManager
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys

# --- Discord通知用設定 ---
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")

def send_discord_notification(message):
    if not DISCORD_WEBHOOK_URL: return
    data = {"content": message}
    headers = {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}
    req = urllib.request.Request(DISCORD_WEBHOOK_URL, data=json.dumps(data).encode(), headers=headers)
    try:
        urllib.request.urlopen(req)
    except Exception as e:
        print(f"Discord通知エラー: {e}")

# ==========================================================
# ★プレート正規化関数
# TMAページの表示テキストは伝統的な「地名 分類番号 かな 一連番号」の
# スペース区切り表記のことがあるため、取得した瞬間にここで正規化する。
# 全角/半角スペース・タブ・改行などの空白類を位置を問わず全除去する。
# GAS側のnormalizePlate()と同じ考え方に合わせている。
# ==========================================================
def normalize_plate(s):
    if not s:
        return ""
    return re.sub(r'[\s\u3000]', '', str(s)).strip()

# ==========================================================
# ★紛らわしい文字の置換
# 英字と見た目が同じキリル文字・ギリシャ文字を英字に置き換え、
# ゼロ幅文字・BOMを除去する。NFKCでは変換されないため個別に対応する。
# ==========================================================
LOOKALIKE_CHAR_MAP = str.maketrans({
    # キリル文字（大文字）
    'А': 'A', 'В': 'B', 'Е': 'E', 'К': 'K', 'М': 'M', 'Н': 'H', 'О': 'O',
    'Р': 'P', 'С': 'C', 'Т': 'T', 'У': 'Y', 'Х': 'X', 'Ѕ': 'S', 'І': 'I', 'Ј': 'J',
    # キリル文字（小文字）
    'а': 'a', 'е': 'e', 'о': 'o', 'р': 'p', 'с': 'c', 'у': 'y', 'х': 'x',
    'ѕ': 's', 'і': 'i', 'ј': 'j', 'к': 'k', 'м': 'm', 'н': 'h', 'т': 't', 'в': 'b',
    # ギリシャ文字（大文字）
    'Α': 'A', 'Β': 'B', 'Ε': 'E', 'Ζ': 'Z', 'Η': 'H', 'Ι': 'I', 'Κ': 'K',
    'Μ': 'M', 'Ν': 'N', 'Ο': 'O', 'Ρ': 'P', 'Τ': 'T', 'Υ': 'Y', 'Χ': 'X',
    # ギリシャ文字（小文字）
    'ο': 'o', 'ν': 'v', 'ρ': 'p',
    # ゼロ幅文字・BOM（除去）
    '\u200b': None, '\u200c': None, '\u200d': None, '\u2060': None, '\ufeff': None,
})

def normalize_lookalike_chars(s):
    if not s:
        return ""
    return str(s).translate(LOOKALIKE_CHAR_MAP)

# 1. ログイン情報設定
LOGIN_URL = "https://dailycheck.tc-extsys.jp/tcrappsweb/web/login/tawLogin.html"
USER_ID_1 = os.environ.get("TMA_ID_1", "0030")
USER_ID_2 = os.environ.get("TMA_ID_2", "")
# PW_MODE環境変数（mode1/mode2）に応じてPWを切り替える（ポータルのPWモード切替と連携）
PW_MODE = os.environ.get('PW_MODE', 'mode1').lower()
PASSWORD_MAP = {
    "mode1": os.environ.get("TMA_PW_MODE1", ""),
    "mode2": os.environ.get("TMA_PW_MODE2", "")
}
PASSWORD = PASSWORD_MAP.get(PW_MODE, os.environ.get("TMA_PW_MODE1", ""))
print(f"[PWモード] {PW_MODE} を使用")

# 2. 設定
PRODUCTION_SHEET_URL = "https://docs.google.com/spreadsheets/d/1LQwnhCgHZByC-JryFSW2xfQMMG08gvLrboXPCJyvVN0/edit"
# ★JKS本体スプレッドシートID
JKS_SHEET_ID = "1sHT_qmnAV6gfQ--MMmK-WVhFqgxzDTTRwFXmAwifozI"

CSV_FILE_NAME = "station_code_map.csv"
INSPECTION_SHEET_URL = "https://docs.google.com/spreadsheets/d/1QvT_eA1ir-cjOcI1_WDDqjpFlrsBWjjfeqgRduEw4xI/edit"

# 3. Google認証
SERVICE_ACCOUNT_KEY_FILE = "service_account.json"
if not os.path.exists(SERVICE_ACCOUNT_KEY_FILE):
    print("!! エラー: 認証キーファイルが見つかりません。")
    sys.exit(1)

gc = gspread.service_account(filename=SERVICE_ACCOUNT_KEY_FILE)

# ==========================================================
# ★上限到達済みリトライを示す専用例外
# with_retryが5回とも失敗した場合にこれを送出する。
# この時点で「上限到達」通知は送信済みのため、外側の
# 「重大なエラー」通知と重複させないための目印として使う。
# ==========================================================
class RetryExhaustedError(Exception):
    pass

# ==========================================================
# リトライ付きAPI呼び出しラッパー（書き込み専用）
# Google Sheets APIの一時的なエラー(5xx, 429)のみリトライする
# 5回, 1→2→4→8→16秒の指数バックオフ
# ★label: どの書き込み処理か判別するための表示名（Discord通知用）
# ★リトライ試行のたびにDiscord通知。5回とも失敗した場合は
#   「上限到達」専用通知のみ送り、以後は外側で重複通知しない
# ==========================================================
def with_retry(func, *args, label="不明な処理", **kwargs):
    max_retries = 5
    delay = 1
    last_exception = None
    for attempt in range(1, max_retries + 1):
        try:
            return func(*args, **kwargs)
        except gspread.exceptions.APIError as e:
            status_code = None
            try:
                status_code = e.response.status_code
            except Exception:
                pass
            is_retryable = (status_code == 429) or (status_code is not None and 500 <= status_code < 600)
            if not is_retryable:
                raise
            if attempt == max_retries:
                send_discord_notification(f"⛔ {label} への書き込みに{max_retries}回失敗。時間をおいて再実行してください。")
                raise RetryExhaustedError(f"{label}: 上限{max_retries}回リトライしても失敗 ({e})") from e
            print(f"   !! [リトライ {attempt}/{max_retries}] APIエラー(status={status_code})。{delay}秒後に再試行します...")
            send_discord_notification(f"⚠️ [リトライ {attempt}/{max_retries}] {label} への書き込みを再試行中...")
            last_exception = e
            sleep(delay)
            delay *= 2
    if last_exception:
        raise last_exception

collected_data = []

if NEEDS_SCRAPE:
    # ==========================================================
    # I. リスト読み込み
    # ==========================================================
    if not os.path.exists(CSV_FILE_NAME):
        raise FileNotFoundError(f"エラー: '{CSV_FILE_NAME}' が見つかりません。")

    df_map = pd.read_csv(CSV_FILE_NAME)
    df_map.columns = df_map.columns.str.strip()
    if 'area' in df_map.columns: df_map = df_map.rename(columns={'area': 'city'})
    if 'station_name' in df_map.columns: df_map = df_map.rename(columns={'station_name': 'station'})
    if 'status' not in df_map.columns: df_map['status'] = ""

    if TARGET_AREA == 'force_all':
        df_active = df_map.copy()
    else:
        filter_mask = df_map['status'].astype(str).str.lower().isin(['checked', 'unnecessary', '7days_rule'])
        df_active = df_map[~filter_mask].copy()

        # マッピング方式によるエリアの抽象化
        area_map = {
            'yamato': '大和',
            'ebina': '海老名',
            'nakahara': '中原'
        }
        if TARGET_AREA in area_map:
            df_active = df_active[df_active['city'].str.contains(area_map[TARGET_AREA], na=False)].copy()

    target_stations_raw = df_active.drop_duplicates(subset=['stationCd']).to_dict('records')

    # inspectionlogを用いた動的フィルタリング
    # ★担当ステーション基準（2026-12-14）: force_allも含め、inspectionlog(本部リスト)に
    #   存在するステーションだけを取得対象にする。force_allはステータスによる絞り込みのみ行わない
    try:
        inspection_sh_key = INSPECTION_SHEET_URL.split('/d/')[1].split('/edit')[0]
        sh_inspection = with_retry(gc.open_by_key, inspection_sh_key, label="inspectionlog取得(open)")
        ws_inspection = with_retry(sh_inspection.worksheet, "inspectionlog", label="inspectionlog取得(worksheet)")
        inspection_values = with_retry(ws_inspection.get_all_values, label="inspectionlog取得(values)")
    except Exception as e:
        print(f"!! エラー: inspectionlogの取得に失敗しました。")
        raise e

    def normalize_station_name(name):
        if pd.isna(name) or name is None: return ""
        return normalize_lookalike_chars(unicodedata.normalize('NFKC', str(name))).replace(' ', '').replace('　', '').lower()

    inspection_status_map = {}
    if len(inspection_values) > 1:
        for row in inspection_values[1:]:
            if len(row) > 5:
                norm_station = normalize_station_name(row[1])
                if norm_station:
                    if norm_station not in inspection_status_map: inspection_status_map[norm_station] = []
                    inspection_status_map[norm_station].append(str(row[5]).strip().lower())

    final_target_stations = []
    skip_statuses = ['checked', 'unnecessary', '7days_rule']
    for item in target_stations_raw:
        norm_station = normalize_station_name(item.get('station', ''))
        if not norm_station: continue

        # ★担当外: inspectionlog(本部リスト)に存在しないステーションは取得しない
        #   （旧仕様: 「未登録(新設)」として巡回対象に追加していた → 廃止）
        if norm_station not in inspection_status_map:
            print(f"   -> [担当外] inspectionlogに無いためスキップ: {item.get('station')}")
            continue

        # force_allはステータスに関係なく全件取得
        if TARGET_AREA == 'force_all':
            final_target_stations.append(item)
            continue

        # ログに存在する場合は、ステータスによる絞り込みを実行
        if not all((s in skip_statuses) for s in inspection_status_map[norm_station]):
            final_target_stations.append(item)

    target_stations = final_target_stations

    if len(target_stations) == 0:
        send_discord_notification(f"⚠️ 【データなし】 {TARGET_AREA.upper()} 更新対象データがありません。")
        if STAGE == 'scrape':
            with open(COLLECTED_DATA_FILE, "w", encoding="utf-8") as f:
                json.dump({"target_area": TARGET_AREA, "collected_data": []}, f, ensure_ascii=False)
        sys.exit()

    # ==========================================================
    # ドライバ設定
    # ==========================================================
    options = Options()
    options.add_argument('--headless')
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)

    try:
        # ==========================================================
        # II. データ収集
        # ==========================================================
        prod_sh_key = PRODUCTION_SHEET_URL.split('/d/')[1].split('/edit')[0]
        sh_prod = gc.open_by_key(prod_sh_key)

        driver.get(LOGIN_URL)
        sleep(3)
        driver.find_element(By.ID, "cardNo1").send_keys(USER_ID_1)
        driver.find_element(By.ID, "cardNo2").send_keys(USER_ID_2)
        driver.find_element(By.ID, "password").send_keys(PASSWORD)
        driver.find_element(By.ID, "password").send_keys(Keys.RETURN)
        sleep(5)
        driver.get("https://dailycheck.tc-extsys.jp/tcrappsweb/web/routineStation.html")
        sleep(2)

        for i, item in enumerate(target_stations):
            if (i > 0) and (i % 20 == 0):
                try:
                    ws_status = sh_prod.worksheet("SystemStatus")
                    ws_status.update([["progress", i, len(target_stations)]], "A1")
                except: pass

            station_name = item.get('station', '不明')
            station_cd = str(item.get('stationCd', '')).replace('.0', '')
            city = str(item.get('city', 'other')).strip()

            print(f"[{i+1}/{len(target_stations)}] {station_name}...")
            driver.get(f"https://dailycheck.tc-extsys.jp/tcrappsweb/web/routineStationVehicle.html?stationCd={station_cd}")
            sleep(2)

            soup = BeautifulSoup(driver.page_source, "lxml")
            car_boxes = soup.find_all("div", class_="car-list-box")

            # タイムライン開始時刻取得 (DOMに依存せず現在時刻のHH:00を使用)
            now_jst = datetime.now(timezone(timedelta(hours=+9)))
            start_time_str = now_jst.strftime('%Y-%m-%d %H:00')

            for box in car_boxes:
                try:
                    title = box.find("div", class_="car-list-title-area").get_text(strip=True)
                    plate_raw, model = title.split(" / ") if " / " in title else (title, "")
                    # ★ここでTMA表示由来の空白（表示フォーマットのスペース区切り）を正規化して除去
                    plate = normalize_plate(plate_raw)

                    status_list = []
                    data_cells = []
                    for r in box.find("table", class_="timetable").find_all("tr"):
                        cells = r.find_all("td")
                        if cells and any(x in (cells[0].get("class", [])) for x in ["vacant", "full", "impossible", "others"]):
                            data_cells = cells
                            break

                    if data_cells:
                        for cell in data_cells:
                            sym = "○" if "vacant" in cell.get("class", []) else ("s" if "impossible" in cell.get("class", []) else "×")
                            for _ in range(int(cell.get("colspan", 1))): status_list.append(sym)

                    if len(status_list) < 288: status_list += ["×"] * (288 - len(status_list))
                    collected_data.append([city, station_name, plate, model.strip(), start_time_str, "".join(status_list)])
                except: pass

        if STAGE == 'scrape':
            # ★scrape専用: 収集結果をJSONに保存。書き込みはwrite jobに任せる
            with open(COLLECTED_DATA_FILE, "w", encoding="utf-8") as f:
                json.dump({"target_area": TARGET_AREA, "collected_data": collected_data}, f, ensure_ascii=False)
            print(f"\n[scrape完了] {len(collected_data)}件を{COLLECTED_DATA_FILE}に保存しました。")

    except Exception as e:
        print(f"\nエラー発生のため停止: {e}")
        if not isinstance(e, RetryExhaustedError):
            send_discord_notification(f"❌ 【重大なエラー】 {TARGET_AREA.upper()} スクレイピング停止:\n```{e}```")
        sys.exit(1)

    finally:
        if 'driver' in locals(): driver.quit()
        try:
            sh_prod_fin = gc.open_by_key(prod_sh_key)
            ws_status_fin = sh_prod_fin.worksheet("SystemStatus")
            ws_status_fin.clear()
        except: pass

if NEEDS_WRITE:
    if STAGE == 'write':
        # ★write専用: scrape jobがartifactとして保存したJSONを読み込む
        if not os.path.exists(COLLECTED_DATA_FILE):
            print(f"!! エラー: {COLLECTED_DATA_FILE} が見つかりません（scrape jobのartifactを確認してください）。")
            sys.exit(1)
        with open(COLLECTED_DATA_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
        collected_data = payload.get("collected_data", [])
        TARGET_AREA = payload.get("target_area", TARGET_AREA)

    try:
        # ==========================================================
        # III. 二重書き込み (予約管理メイン & JKS本体)
        # ==========================================================
        if collected_data:
            print("\n[III.データ保存] 両シートへ書き込みます...")
            prod_sh_key = PRODUCTION_SHEET_URL.split('/d/')[1].split('/edit')[0]
            sh_prod = gc.open_by_key(prod_sh_key)
            # ★JKS本体もオープンしておく
            sh_jks = gc.open_by_key(JKS_SHEET_ID)

            df_output = pd.DataFrame(collected_data, columns=['city', 'station', 'plate', 'model', 'getTime', 'rsvData'])

            for area in df_output['city'].unique():
                df_area = df_output[df_output['city'] == area].copy()
                area_name = str(area).replace('市', '').strip()
                work_sheet_name = f"{area_name}_更新用"
                df_to_write = df_area.drop(columns=['city'])
                data_to_upload = [df_to_write.columns.values.tolist()] + df_to_write.values.tolist()

                # 1. 予約管理メイン（旧CarData_Ryu）への書き込み
                try:
                    try: ws_prod = with_retry(sh_prod.worksheet, work_sheet_name, label=f"予約管理メイン/{work_sheet_name}")
                    except gspread.WorksheetNotFound: ws_prod = with_retry(sh_prod.add_worksheet, title=work_sheet_name, rows=len(df_area)+10, cols=10, label=f"予約管理メイン/{work_sheet_name}")
                    with_retry(ws_prod.clear, label=f"予約管理メイン/{work_sheet_name}")
                    with_retry(ws_prod.update, data_to_upload, range_name='A1', label=f"予約管理メイン/{work_sheet_name}")
                    print(f"   -> 予約管理メイン: '{work_sheet_name}' 更新完了")
                except Exception as e:
                    if isinstance(e, RetryExhaustedError): raise
                    raise Exception(f"予約管理メインへの書き込みに失敗しました: {e}")

                # 2. JKS本体 への書き込み (ID: 16HYziQ...)
                try:
                    try: ws_jks = with_retry(sh_jks.worksheet, work_sheet_name, label=f"JKS本体/{work_sheet_name}")
                    except gspread.WorksheetNotFound:
                        # 1ミリの不整合も許さないため、JKS側にシートがない場合はエラーで停止
                        raise Exception(f"JKS本体側に '{work_sheet_name}' タブが見つかりません。")
                    with_retry(ws_jks.clear, label=f"JKS本体/{work_sheet_name}")
                    with_retry(ws_jks.update, data_to_upload, range_name='A1', label=f"JKS本体/{work_sheet_name}")
                    print(f"   -> JKS本体: '{work_sheet_name}' 更新完了")
                except Exception as e:
                    if isinstance(e, RetryExhaustedError): raise
                    raise Exception(f"JKS本体への同時書き込みに失敗しました: {e}")

            # force_all完了後: GASのforceAllAbsenceCheckを呼び出してTMA不在シートを上書き更新
            if TARGET_AREA == 'force_all':
                GAS_URL = "https://script.google.com/macros/s/AKfycby_h_EtlHsp2Tx_5RZdaY9RBimo4D6ASJrHLwwo1pOGtrHS0kjJxPGL0jfA9Sd5S8Ts/exec"
                try:
                    req = urllib.request.Request(
                        GAS_URL + "?action=forceAllAbsenceCheck",
                        headers={"User-Agent": "Mozilla/5.0"}
                    )
                    with urllib.request.urlopen(req, timeout=60) as res:
                        gas_result = json.loads(res.read().decode())
                        print(f"[forceAllAbsenceCheck] {gas_result}")
                except Exception as e:
                    print(f"!! [警告] forceAllAbsenceCheck呼び出し失敗: {e}")
                    send_discord_notification(f"⚠️ 【警告】 force_all完了後のTMA不在チェック呼び出しに失敗しました:\n```{e}```")

            status_prefix = "【全件強制更新】" if TARGET_AREA == 'force_all' else "【更新完了】"
            send_discord_notification(f"✅ {status_prefix} {TARGET_AREA.upper()} 両シートの更新が完了しました！")

    except Exception as e:
        print(f"\nエラー発生のため停止: {e}")
        if not isinstance(e, RetryExhaustedError):
            send_discord_notification(f"❌ 【重大なエラー】 {TARGET_AREA.upper()} スクレイピング停止:\n```{e}```")
        sys.exit(1)
