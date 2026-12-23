"""
기상청 API 허브의 라디오존데 자료로 Skew-T Log-P 단열선도를 그리는 코드

GitHub Actions에서 매일 실행
결과는 docs/ 에 저장하고 README의 최신 단열선도도 같이 바꿈
"""

import codecs, json, os, re, shutil, sys, tempfile, time, urllib.parse, warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

warnings.filterwarnings("ignore")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm
import numpy as np
import pandas as pd
import requests

import metpy.calc as mpcalc
from metpy.plots import SkewT
from metpy.units import units


# 0. URL 확인
# 기상청 주소가 맞는지 보고, 로그에 API KEY가 나오지 않게 가리는 부분

def _validate_api_url(url: str) -> str:
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        print("[error] KMA_API_URL 파싱 실패"); sys.exit(1)

    if parsed.scheme != "https":
        print(f"[error] 허용되지 않는 URL 스킴: {parsed.scheme!r}"); sys.exit(1)

    _ALLOWED = ("apihub.kma.go.kr", "data.kma.go.kr", "apis.data.go.kr")
    host = parsed.hostname or ""
    if not any(host == h or host.endswith("." + h) for h in _ALLOWED):
        print(f"[error] 허용되지 않는 호스트: {host!r}"); sys.exit(1)
    return url


def _mask_url(url: str) -> str:
    try:
        p = urllib.parse.urlparse(url)
        return urllib.parse.urlunparse(p._replace(query="***"))
    except Exception:
        return "***"


# 1. 설정
# API URL은 GitHub Secret에 저장한 값을 사용

API_URL = _validate_api_url(os.environ.get("KMA_API_URL", "").strip())

OUTPUT_DIR      = Path("docs")
OUTPUT_DIR.mkdir(exist_ok=True)

RAW_PATH        = OUTPUT_DIR / "original.txt"
TMP_PATH        = Path(tempfile.gettempdir()) / "zonde_raw.txt"
PLOT_DARK_PATH  = OUTPUT_DIR / "skewt_dark.png"
PLOT_LIGHT_PATH = OUTPUT_DIR / "skewt_light.png"
PLOT_LATEST     = OUTPUT_DIR / "skewt_latest.png"
META_PATH       = OUTPUT_DIR / "meta.json"

KST       = timezone(timedelta(hours=9))
NOW       = datetime.now(KST)
DATE_STR  = NOW.strftime("%Y년 %m월 %d일 %H:%M KST")
FILE_DATE = NOW.strftime("%Y%m%d")

MIN_LEVELS = 5   # 관측 레벨이 이것보다 적으면 그리지 않음

# 한글 폰트 (Noto Sans CJK, SIL OFL 1.1)
# 위에서부터 찾아서 처음 나오는 폰트 사용
_FONT_CANDIDATES = [
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
    "/System/Library/Fonts/AppleSDGothicNeo.ttc",
    "/Library/Fonts/NanumGothic.ttf",
    "C:/Windows/Fonts/malgun.ttf",
    "C:/Windows/Fonts/gulim.ttc",
]
_FONT_PATH = next((p for p in _FONT_CANDIDATES if Path(p).exists()), None)

if _FONT_PATH:
    # 직접 등록해야 Actions에서도 폰트를 찾을 수 있음
    fm.fontManager.addfont(_FONT_PATH)
    _KO_FP = fm.FontProperties(fname=_FONT_PATH)
    _font_name = _KO_FP.get_name()
    matplotlib.rcParams["font.family"] = _font_name
    matplotlib.rcParams["axes.unicode_minus"] = False
    print(f"[ok] 한글 폰트: {_FONT_PATH}  ({_font_name})")
else:
    _KO_FP = None
    matplotlib.rcParams["axes.unicode_minus"] = False
    print("[warn] 한글 폰트 없음, 기본 폰트 사용 (한글이 깨질 수 있음)")


def kfont(size: float = 10, bold: bool = False) -> fm.FontProperties:
    """한글 폰트 설정, 없으면 기본 폰트 사용"""
    if _KO_FP is None:
        fp = fm.FontProperties(size=size)
    else:
        fp = fm.FontProperties(fname=_KO_FP.get_file(), size=size)
    if bold:
        fp.set_weight("bold")
    return fp


# 다크 / 라이트 색상
_DARK: dict = dict(
    bg        = "#0a0a0a",
    surface   = "#141414",
    border    = "#2e2e2e",
    text      = "#ededed",
    subtext   = "#a1a1a1",
    grid      = "#222222",
    temp      = "#ff6b6b",
    dew       = "#4fc3f7",
    parcel    = "#ffd54f",
    dry_adi   = "#66bb6a",
    moist_adi = "#26a69a",
    mix_line  = "#ffa726",
    cape_fill = "#ff6b6b",
    cin_fill  = "#8a8a8a",
    lcl_c     = "#ffe082",
    lfc_c     = "#a5d6a7",
    el_c      = "#80deea",
    box_bg    = "#141414",
)

_LIGHT: dict = dict(
    bg        = "#ffffff",
    surface   = "#f6f8fa",
    border    = "#d0d7de",
    text      = "#1f2328",
    subtext   = "#57606a",
    grid      = "#e4e8ec",
    temp      = "#c0392b",
    dew       = "#1565c0",
    parcel    = "#f57f17",
    dry_adi   = "#2e7d32",
    moist_adi = "#00695c",
    mix_line  = "#e65100",
    cape_fill = "#ef9a9a",
    cin_fill  = "#90caf9",
    lcl_c     = "#f9a825",
    lfc_c     = "#2e7d32",
    el_c      = "#0277bd",
    box_bg    = "#f0f2f5",
)


# 2. 데이터 수집
# API에서 자료를 받아 저장하는 부분

def download_raw(url: str, path: Path, tries: int = 3, wait: int = 60) -> bool:
    """자료 다운로드, 3번 다 응답이 없으면 False"""
    print(f"[get] 다운로드: {_mask_url(url)}")
    session = requests.Session()
    session.max_redirects = 5

    for i in range(1, tries + 1):
        if i > 1:
            time.sleep(wait)
        try:
            resp = session.get(url, timeout=60, allow_redirects=True)
        except requests.exceptions.SSLError:
            print("[error] SSL 오류"); sys.exit(1)
        except (requests.exceptions.Timeout,
                requests.exceptions.ConnectionError) as e:
            print(f"[warn] 응답 없음 ({i}/{tries}): {type(e).__name__}")
            continue

        # 5xx는 서버 문제라 다시 시도, 4xx는 URL이나 KEY 문제라 바로 종료
        if resp.status_code >= 500:
            print(f"[warn] 서버 오류 ({i}/{tries}): {resp.status_code}")
            continue
        if resp.status_code >= 400:
            print(f"[error] HTTP 오류: {resp.status_code}"); sys.exit(1)
        if "html" in resp.headers.get("Content-Type", "").lower():
            print("[error] HTML 응답을 받음. API URL과 키를 확인할 것"); sys.exit(1)

        path.write_bytes(resp.content)
        print(f"[ok] 다운로드 완료: {len(resp.content):,} bytes")
        return True

    return False


def skip(reason: str) -> None:
    """이번 갱신은 건너뛰고 기존 그림 유지 (실패 알림 안 감)"""
    print(f"[skip] {reason}, 이번 갱신은 건너뜀")
    sys.exit(0)


def recode(path: Path, src: str = "euc-kr", dst: str = "utf-8") -> None:
    with codecs.open(path, "r", src, errors="replace") as f:
        text = f.read()
    with codecs.open(path, "w", dst) as f:
        f.write(text)
    print(f"[ok] 인코딩 변환: {src} -> {dst}")


# 3. 데이터 정리
# 기압, 기온, 이슬점이 다 있는 레벨만 사용

_COLS = ["YYMMDDHHMI", "STN", "PA", "GH", "TA", "TD", "WD", "WS", "FLAG"]


def load_data(path: Path) -> pd.DataFrame:
    df = pd.read_csv(
        path, sep=r"\s+", comment="#", header=None,
        names=_COLS, na_values=[-999.0, -9999.0],
    )
    df["datetime"] = pd.to_datetime(
        df["YYMMDDHHMI"], format="%Y%m%d%H%M", errors="coerce")
    df = (
        df.dropna(subset=["PA", "TA", "TD"])
          .sort_values("PA", ascending=False)
          .reset_index(drop=True)
    )
    print(f"[ok] 데이터 로드: {len(df)}개 레벨  "
          f"({df['PA'].max():.0f} ~ {df['PA'].min():.0f} hPa)")
    return df


# 4. 지수 계산
# CAPE, CIN, LCL, LFC, EL 등을 계산하는 부분, 계산이 안 되는 값은 None

def _safe(fn, *args, **kw):
    try:
        result = fn(*args, **kw)
        if isinstance(result, tuple) and len(result) == 2:
            if np.isnan(result[0].magnitude) or np.isnan(result[1].magnitude):
                print(f"    [warn] {fn.__name__}: nan, None 처리")
                return None
        return result
    except Exception as e:
        print(f"    [warn] {fn.__name__} 실패: {e}")
        return None


def compute(df: pd.DataFrame) -> dict:
    p  = df["PA"].values * units.hPa
    t  = df["TA"].values * units.degC
    td = df["TD"].values * units.degC
    gh = df["GH"].values
    wd = df["WD"].values
    ws = df["WS"].values

    prof          = mpcalc.parcel_profile(p, t[0], td[0]).to("degC")
    cape_q, cin_q = mpcalc.cape_cin(p, t, td, prof)

    lcl  = _safe(mpcalc.lcl, p[0], t[0], td[0])
    lfc  = _safe(mpcalc.lfc, p, t, td, which="bottom")
    el   = _safe(mpcalc.el,  p, t, td)
    pwat = _safe(mpcalc.precipitable_water, p, td)

    shr06 = None
    srh   = None
    mask  = ~np.isnan(wd) & ~np.isnan(ws)
    if mask.sum() >= 2:
        try:
            u, v = mpcalc.wind_components(
                ws[mask] * units("m/s"),
                wd[mask] * units.degrees,
            )
            shr_res = _safe(mpcalc.bulk_shear, p[mask], u, v,
                            depth=6000 * units.meter)
            if shr_res is not None:
                u_s, v_s = shr_res
                shr06 = float(np.sqrt(u_s.magnitude**2 + v_s.magnitude**2))
            srh_res = _safe(mpcalc.storm_relative_helicity,
                            p[mask], u, v, depth=3000 * units.meter)
            if srh_res is not None:
                srh = float(srh_res[2].magnitude)
        except Exception as e:
            print(f"    [warn] 윈드 파라미터 계산 실패: {e}")

    return dict(
        p=p, t=t, td=td, gh=gh, wd=wd, ws=ws,
        prof=prof, cape=cape_q, cin=cin_q,
        lcl=lcl, lfc=lfc, el=el,
        pwat=pwat, shr06=shr06, srh=srh,
    )


# 5. 단열선도 그리기

def _draw_one(params: dict, date_str: str, C: dict, save_path: Path) -> None:
    """테마 하나로 단열선도를 그려서 저장"""
    p, t, td, prof = params["p"], params["t"], params["td"], params["prof"]
    lcl, lfc, el   = params["lcl"], params["lfc"], params["el"]
    cape = params["cape"].magnitude
    cin  = params["cin"].magnitude

    plt.close("all")

    fig  = plt.figure(figsize=(9, 11), facecolor=C["bg"])
    skew = SkewT(fig, rotation=45)
    ax   = skew.ax
    ax.set_facecolor(C["bg"])
    for sp in ax.spines.values():
        sp.set_edgecolor(C["border"])

    # 등압선
    for pres in [1000, 925, 850, 700, 600, 500, 400, 300, 250, 200, 150, 100]:
        ax.axhline(pres, lw=0.6, color=C["grid"], zorder=0)

    # 건조 단열선, 습윤 단열선, 포화 혼합비선
    skew.plot_dry_adiabats(
        colors=C["dry_adi"],   linewidth=0.8, linestyle="--", alpha=0.45)
    skew.plot_moist_adiabats(
        colors=C["moist_adi"], linewidth=0.8, linestyle="-.", alpha=0.45)
    skew.plot_mixing_lines(
        colors=C["mix_line"],  linewidth=0.65, linestyle=":", alpha=0.50,
        pressure=np.arange(100, 1051, 10) * units.hPa)

    # CAPE, CIN 영역 색칠
    skew.shade_cape(p, t, prof, facecolor=C["cape_fill"], alpha=0.25)
    skew.shade_cin (p, t, prof, facecolor=C["cin_fill"],  alpha=0.25)

    # 기온, 이슬점, 공기덩어리
    skew.plot(p, t,    C["temp"],   lw=2.2, label="Temp (T)",       zorder=4)
    skew.plot(p, td,   C["dew"],    lw=2.2, linestyle="dashed",
              label="Dew (Td)", zorder=4)
    skew.plot(p, prof, C["parcel"], lw=1.6, linestyle=(0, (4, 3)),
              label="Parcel", zorder=4)

    # 관측한 레벨에 점 찍기
    skew.plot(p, t,  C["temp"], linestyle="none",
              marker="o", markersize=4.5, alpha=0.80, zorder=5)
    skew.plot(p, td, C["dew"],  linestyle="none",
              marker="o", markersize=4.5, alpha=0.80, zorder=5)

    # LCL, LFC, EL 표시
    def _mark(pair, color, marker, label):
        if pair is None:
            return
        pv, tv = pair[0].to("hPa"), pair[1].to("degC")
        if np.isnan(pv.magnitude) or np.isnan(tv.magnitude):
            return
        skew.plot(pv, tv, linestyle="none",
                  marker=marker, markersize=12, color=color,
                  markeredgecolor=C["text"], markeredgewidth=1.1,
                  zorder=7, label=label)

    _mark(lcl, C["lcl_c"], "^", "LCL")
    _mark(lfc, C["lfc_c"], "s", "LFC")
    _mark(el,  C["el_c"],  "D", "EL")

    # 축
    ax.set_ylim(1050, 100)
    ax.set_xlim(-40, 45)
    ax.set_xlabel("Temp (°C)",   color=C["subtext"], fontsize=11,
                  fontproperties=kfont(11))
    ax.set_ylabel("Pressure (hPa)", color=C["subtext"], fontsize=11,
                  fontproperties=kfont(11))
    ax.tick_params(colors=C["subtext"])

    # 제목
    ax.set_title(
        f"Skew-T Log-P Diagram\n{date_str}",
        color=C["text"], fontsize=13, fontweight="bold", pad=12,
        fontproperties=kfont(13, bold=True),
    )

    # 왼쪽 아래 지수 표시
    def _fmt(pair):
        if pair is None:
            return "N/A"
        return f"{pair[0].to('hPa').magnitude:.0f} hPa  /  {pair[1].to('degC').magnitude:.1f} \u00b0C"

    lines = [
        f"CAPE  :  {cape:>8.1f}  J/kg",
        f"CIN   :  {cin:>8.1f}  J/kg",
        f"LCL   :  {_fmt(lcl)}",
        f"LFC   :  {_fmt(lfc)}",
        f"EL    :  {_fmt(el)}",
    ]
    if params["pwat"] is not None:
        lines.append(f"PWAT  :  {params['pwat'].to('mm').magnitude:>5.1f}  mm")
    if params["shr06"] is not None:
        lines.append(f"SHR06 :  {params['shr06']:>5.1f}  m/s")
    if params["srh"] is not None:
        lines.append(f"SRH   :  {params['srh']:>6.1f}  m\u00b2/s\u00b2")

    ax.text(
        0.015, 0.015, "\n".join(lines),
        transform=ax.transAxes, fontsize=8.5,
        color=C["text"], va="bottom", fontfamily="monospace",
        bbox=dict(facecolor=C["box_bg"], edgecolor=C["border"],
                  alpha=0.92, pad=6, boxstyle="round,pad=0.5"),
    )

    # 범례 (같은 이름은 한 번만)
    handles, labels = ax.get_legend_handles_labels()
    seen, h_out, l_out = set(), [], []
    for h, lb in zip(handles, labels):
        if lb.startswith("_") or lb in seen:
            continue
        seen.add(lb); h_out.append(h); l_out.append(lb)
    ax.legend(h_out, l_out, loc="upper right", fontsize=8.5,
              facecolor=C["box_bg"], edgecolor=C["border"],
              labelcolor=C["text"], framealpha=0.92,
              prop=kfont(8.5))

    plt.tight_layout()
    plt.savefig(save_path, dpi=150, bbox_inches="tight",
                facecolor=fig.get_facecolor())
    plt.close(fig)
    print(f"[ok] 저장: {save_path}")


def draw_both(params: dict, date_str: str) -> None:
    _draw_one(params, date_str, _DARK,  PLOT_DARK_PATH)
    _draw_one(params, date_str, _LIGHT, PLOT_LIGHT_PATH)
    shutil.copy2(PLOT_DARK_PATH, PLOT_LATEST)
    print(f"[ok] 하위 호환 복사: {PLOT_LATEST}")


# 6. meta.json 저장
# 웹페이지에서 사용할 값을 저장하는 부분

def last_obs_time() -> str | None:
    """마지막으로 그린 자료의 관측 시각 (UTC)"""
    if not META_PATH.exists():
        return None
    return json.loads(META_PATH.read_text(encoding="utf-8")).get("obs_time")


def save_meta(df: pd.DataFrame, params: dict, obs_time: str) -> None:
    def _pv(pair, i):
        if pair is None:
            return None
        mag = (pair[i].to("hPa") if i == 0 else pair[i].to("degC")).magnitude
        return None if np.isnan(mag) else round(float(mag), 1)

    table = (
        df[["PA", "GH", "TA", "TD", "WD", "WS"]]
        .replace({float("nan"): None})
        .round(1)
        .to_dict(orient="records")
    )
    meta = {
        "generated" : DATE_STR,
        "file_date" : FILE_DATE,
        "obs_time"  : obs_time,
        "cape"      : round(float(params["cape"].magnitude), 1),
        "cin"       : round(float(params["cin"].magnitude),  1),
        "lcl_p"     : _pv(params["lcl"], 0), "lcl_t": _pv(params["lcl"], 1),
        "lfc_p"     : _pv(params["lfc"], 0), "lfc_t": _pv(params["lfc"], 1),
        "el_p"      : _pv(params["el"],  0), "el_t":  _pv(params["el"],  1),
        "pwat"      : (round(float(params["pwat"].to("mm").magnitude), 1)
                       if params["pwat"] is not None else None),
        "shr06"     : (round(params["shr06"], 1)
                       if params["shr06"] is not None else None),
        "srh"       : (round(params["srh"], 1)
                       if params["srh"] is not None else None),
        "levels"    : table,
    }
    META_PATH.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[ok] 메타데이터 저장: {META_PATH}  ({len(table)}개 레벨)")


# 7. README 갱신
# SKEWT_AUTO_START ~ SKEWT_AUTO_END 사이만 바꿈

def update_readme(params: dict) -> None:
    cape = params["cape"].magnitude
    cin  = params["cin"].magnitude

    def badge(label, value, color):
        v = f"{value:.0f}%20J%2Fkg" if value is not None else "N%2FA"
        return f"![{label}](https://img.shields.io/badge/{label}-{v}-{color})"

    badges = badge("CAPE", cape, "orange") + "  " + badge("CIN", cin, "blue")
    block  = (
        "<!-- SKEWT_AUTO_START -->\n"
        f"### 최신 단열선도 ({DATE_STR})\n\n"
        f"{badges}\n\n"
        "| 다크 | 라이트 |\n"
        "|------|--------|\n"
        "| ![Skew-T Dark](docs/skewt_dark.png) |"
        " ![Skew-T Light](docs/skewt_light.png) |\n"
        "<!-- SKEWT_AUTO_END -->"
    )
    readme = Path("README.md")
    if not readme.exists():
        readme.write_text(
            "# ZONDE API Analyze\n\n기상청 API 허브를 이용한 "
            "Skew-T Log-P 단열선도 자동 생성\n\n" + block, encoding="utf-8")
    else:
        content = readme.read_text(encoding="utf-8")
        pattern = r"<!-- SKEWT_AUTO_START -->.*?<!-- SKEWT_AUTO_END -->"
        if re.search(pattern, content, re.DOTALL):
            content = re.sub(pattern, block, content, flags=re.DOTALL)
        else:
            content += "\n\n" + block
        readme.write_text(content, encoding="utf-8")
    print("[ok] README.md 갱신 완료")


# 실행

def main():
    if not API_URL:
        print("[error] 환경변수 KMA_API_URL 이 설정되지 않았습니다.")
        print("    GitHub: Settings > Secrets 에 KMA_API_URL 을 등록하세요.")
        sys.exit(1)

    sep = "=" * 56
    print(f"\n{sep}\n  Skew-T Log-P 단열선도 자동 생성\n  {DATE_STR}\n{sep}\n")

    # 임시 파일로 먼저 받아서 쓸 수 있는 자료인지 확인
    if not download_raw(API_URL, TMP_PATH):
        skip("기상청 서버 응답 없음")
    recode(TMP_PATH)
    try:
        df = load_data(TMP_PATH)
    except Exception as e:
        skip(f"자료를 읽지 못함 ({type(e).__name__})")
    if len(df) < MIN_LEVELS:
        skip(f"관측 레벨 부족 ({len(df)}개)")

    obs_time = str(df["YYMMDDHHMI"].iloc[0])   # UTC
    if obs_time == last_obs_time():
        skip(f"이미 그린 자료 ({obs_time} UTC)")
    print(f"[ok] 관측 시각: {obs_time} UTC")

    # 문제 없으면 docs/ 에 저장
    shutil.copyfile(TMP_PATH, RAW_PATH)
    params = compute(df)

    print(f"\n  CAPE  = {params['cape'].magnitude:.1f} J/kg")
    print(f"  CIN   = {params['cin'].magnitude:.1f} J/kg")
    for key, label in [("lcl","LCL"), ("lfc","LFC"), ("el","EL")]:
        v = params[key]
        if v:
            print(f"  {label}   = {v[0].to('hPa').magnitude:.0f} hPa"
                  f" / {v[1].to('degC').magnitude:.1f} °C")
        else:
            print(f"  {label}   = N/A")
    if params["pwat"] is not None:
        print(f"  PWAT  = {params['pwat'].to('mm').magnitude:.1f} mm")
    if params["shr06"] is not None:
        print(f"  SHR06 = {params['shr06']:.1f} m/s")
    if params["srh"] is not None:
        print(f"  SRH   = {params['srh']:.1f} m²/s²")
    print()

    draw_both(params, DATE_STR)
    save_meta(df, params, obs_time)
    update_readme(params)

    print(f"\n{sep}\n  완료!\n{sep}\n")


if __name__ == "__main__":
    main()
