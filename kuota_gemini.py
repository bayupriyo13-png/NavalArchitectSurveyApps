"""Pencatat kuota harian Gemini API dan klasifikasi galat.

Gemini API tidak menyediakan endpoint untuk membaca sisa kuota, jadi aplikasi
menghitung pemakaiannya sendiri dan menyelaraskannya setiap kali Google
mengembalikan galat kuota (429) yang memuat batas dan waktu tunggu.

Aturan penghitungan (konservatif):
- Permintaan berhasil, respons kosong, dan galat server (5xx/timeout) dihitung
  memakai kuota, karena permintaan tersebut sudah sampai dan diproses server.
- Penolakan kuota (429) dan galat permintaan (400/401/403) tidak dihitung,
  karena permintaan ditolak sebelum diproses model.

Kuota harian Gemini direset pada tengah malam waktu Pasifik (America/Los_Angeles).
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ZONA_RESET = ZoneInfo("America/Los_Angeles")
ZONA_LOKAL = ZoneInfo("Asia/Makassar")

# Jenis galat
KUOTA_HARIAN = "kuota_harian"
BATAS_MENIT = "batas_menit"
SERVER_SIBUK = "server_sibuk"
TIMEOUT = "timeout"
KUNCI_API = "kunci_api"
PERMINTAAN_TIDAK_VALID = "permintaan_tidak_valid"
RESPONS_KOSONG = "respons_kosong"
LAINNYA = "lainnya"

# Galat yang kemungkinan besar sudah memakai kuota.
JENIS_TERHITUNG = {SERVER_SIBUK, TIMEOUT, RESPONS_KOSONG, LAINNYA}
# Galat yang layak dicoba ulang otomatis.
JENIS_LAYAK_ULANG = {SERVER_SIBUK, TIMEOUT, BATAS_MENIT}


@dataclass
class InfoGalat:
    jenis: str
    pesan: str
    retry_detik: float | None = None
    batas: int | None = None

    @property
    def terhitung(self) -> bool:
        return self.jenis in JENIS_TERHITUNG

    @property
    def layak_ulang(self) -> bool:
        return self.jenis in JENIS_LAYAK_ULANG


class ResponsKosong(RuntimeError):
    """Gemini membalas tanpa teks (misalnya diblokir filter keamanan atau terpotong)."""


class AnalisisGagal(RuntimeError):
    """Analisis berhenti; membawa klasifikasi galat terakhir untuk ditampilkan ke pengguna."""

    def __init__(self, info: "InfoGalat", detail: str = ""):
        super().__init__(info.pesan)
        self.info = info
        self.detail = detail


def _durasi_ke_detik(teks: str) -> float | None:
    """Mengubah '17h18m28.69s' atau '62308s' menjadi detik."""
    if not teks:
        return None
    total, ada = 0.0, False
    for nilai, satuan in re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", teks):
        ada = True
        total += float(nilai) * {"h": 3600, "m": 60, "s": 1}[satuan]
    return total if ada else None


def klasifikasi_galat(error: BaseException) -> InfoGalat:
    """Memetakan exception Gemini menjadi jenis galat beserta pesan untuk pengguna."""
    if isinstance(error, ResponsKosong):
        return InfoGalat(RESPONS_KOSONG, "Gemini tidak mengembalikan teks analisis (respons diblokir atau terpotong).")

    kode = getattr(error, "code", None)
    status = str(getattr(error, "status", "") or "").upper()
    teks = str(error)
    teks_upper = teks.upper()

    retry = None
    m = re.search(r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s", teks)
    if m:
        retry = float(m.group(1))
    else:
        m = re.search(r"retry in ([\dhms.\s]+)", teks, re.IGNORECASE)
        if m:
            retry = _durasi_ke_detik(m.group(1))
    batas = None
    m = re.search(r"quotaValue['\"]?\s*:\s*['\"]?(\d+)", teks)
    if m:
        batas = int(m.group(1))

    if kode == 429 or "RESOURCE_EXHAUSTED" in teks_upper or status == "RESOURCE_EXHAUSTED":
        harian = "PERDAY" in teks_upper or "PER DAY" in teks_upper or (retry is not None and retry > 3600)
        if harian:
            return InfoGalat(KUOTA_HARIAN, "Kuota analisis harian Gemini sudah habis.", retry, batas)
        return InfoGalat(BATAS_MENIT, "Batas permintaan per menit Gemini tercapai.", retry, batas)
    if kode in (500, 502, 503) or status in ("UNAVAILABLE", "INTERNAL") or "OVERLOADED" in teks_upper:
        return InfoGalat(SERVER_SIBUK, "Server Gemini sedang penuh atau ramai.")
    if kode in (408, 504) or status == "DEADLINE_EXCEEDED" or "TIMEOUT" in teks_upper or "TIMED OUT" in teks_upper:
        return InfoGalat(TIMEOUT, "Permintaan ke Gemini melewati batas waktu.")
    if kode in (401, 403) or status in ("PERMISSION_DENIED", "UNAUTHENTICATED") or "API KEY" in teks_upper:
        return InfoGalat(KUNCI_API, "API key Gemini tidak valid atau tidak memiliki izin.")
    if kode in (400, 404) or status in ("INVALID_ARGUMENT", "FAILED_PRECONDITION", "NOT_FOUND"):
        return InfoGalat(PERMINTAAN_TIDAK_VALID, "Gemini menolak permintaan (dokumen atau parameter tidak dapat diproses).")
    return InfoGalat(LAINNYA, "Terjadi galat yang tidak dikenal saat menghubungi Gemini.")


def periksa_pdf(data: bytes) -> str | None:
    """Pemeriksaan lokal sebelum dikirim, agar kuota tidak terbuang untuk PDF yang pasti gagal."""
    if not data:
        return "Berkas PDF kosong."
    if not data[:1024].lstrip().startswith(b"%PDF"):
        return "Berkas bukan PDF yang valid atau rusak."
    if b"/Encrypt" in data:
        return "PDF terkunci kata sandi atau terenkripsi. Simpan ulang PDF tanpa proteksi lalu unggah kembali."
    if b"%%EOF" not in data[-4096:]:
        return "PDF tampak terpotong (unggahan tidak lengkap). Unggah ulang berkasnya."
    return None


def waktu_reset(sekarang: datetime | None = None) -> datetime:
    """Waktu reset kuota berikutnya (tengah malam Pasifik), dalam zona waktu lokal (WITA)."""
    sekarang = (sekarang or datetime.now(ZONA_RESET)).astimezone(ZONA_RESET)
    besok = (sekarang + timedelta(days=1)).date()
    reset = datetime(besok.year, besok.month, besok.day, tzinfo=ZONA_RESET)
    return reset.astimezone(ZONA_LOKAL)


@dataclass
class StatusKuota:
    model: str
    batas: int
    berhasil: int
    gagal_terhitung: int
    ditolak: int
    reset: datetime
    terblokir_hingga: datetime | None = None
    alasan_blokir: str = ""

    @property
    def terpakai(self) -> int:
        return self.berhasil + self.gagal_terhitung

    @property
    def sisa(self) -> int:
        return max(0, self.batas - self.terpakai)

    @property
    def habis(self) -> bool:
        return self.sisa <= 0 or (self.terblokir_hingga is not None and self.alasan_blokir == KUOTA_HARIAN)


@dataclass
class CatatanAnalisis:
    """Rekap satu kali klik 'Analisis' untuk ditampilkan ke pengguna."""
    berhasil: bool
    dari_cache: bool = False
    percobaan: list[str] = field(default_factory=list)  # jenis tiap percobaan: "ok" atau jenis galat
    token_masuk: int | None = None
    token_keluar: int | None = None
    pesan: str = ""
    detail_teknis: str = ""
    jenis_gagal: str = LAINNYA
    model_aktif: dict[str, str] = field(default_factory=dict)  # tahap -> model yang berhasil menjawab
    jejak: list[str] = field(default_factory=list)  # urutan model yang dicoba, untuk ditampilkan

    @property
    def kuota_dipakai(self) -> int:
        return sum(1 for p in self.percobaan if p == "ok" or p in JENIS_TERHITUNG)

    @property
    def kuota_tidak_dipakai(self) -> int:
        return len(self.percobaan) - self.kuota_dipakai


class PencatatKuota:
    """Penghitung pemakaian harian per model, dipakai bersama oleh semua sesi pengguna.

    Disimpan ke berkas JSON agar tidak hilang saat halaman dimuat ulang. Bila server
    di-restart dan berkas hilang, hitungan akan diselaraskan kembali oleh galat 429.
    """

    def __init__(self, path: Path, batas_default: int):
        self.path = Path(path)
        self.batas_default = batas_default
        self._lock = threading.Lock()
        self._data = self._muat()

    # -- penyimpanan
    def _muat(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _simpan(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass  # pencatatan kuota tidak boleh menggagalkan analisis

    def _rollover(self, sekarang: datetime) -> None:
        hari = sekarang.astimezone(ZONA_RESET).date().isoformat()
        if self._data.get("tanggal_pasifik") != hari:
            self._data = {"tanggal_pasifik": hari, "model": {}}

    def _model(self, model: str) -> dict:
        return self._data.setdefault("model", {}).setdefault(
            model, {"berhasil": 0, "gagal_terhitung": 0, "ditolak": 0, "batas_terdeteksi": None,
                    "terblokir_hingga": None, "alasan_blokir": ""})

    # -- API publik
    def status(self, model: str, sekarang: datetime | None = None) -> StatusKuota:
        sekarang = sekarang or datetime.now(ZONA_RESET)
        with self._lock:
            self._rollover(sekarang)
            m = self._model(model)
            blokir = None
            if m.get("terblokir_hingga"):
                b = datetime.fromisoformat(m["terblokir_hingga"])
                if b > sekarang:
                    blokir = b.astimezone(ZONA_LOKAL)
                else:
                    m["terblokir_hingga"], m["alasan_blokir"] = None, ""
            return StatusKuota(
                model=model,
                batas=int(m.get("batas_terdeteksi") or self.batas_default),
                berhasil=m["berhasil"],
                gagal_terhitung=m["gagal_terhitung"],
                ditolak=m["ditolak"],
                reset=waktu_reset(sekarang),
                terblokir_hingga=blokir,
                alasan_blokir=m.get("alasan_blokir", "") if blokir else "",
            )

    def catat(self, model: str, jenis: str, info: InfoGalat | None = None,
              sekarang: datetime | None = None) -> None:
        """jenis: 'ok' atau salah satu konstanta jenis galat."""
        sekarang = sekarang or datetime.now(ZONA_RESET)
        with self._lock:
            self._rollover(sekarang)
            m = self._model(model)
            if jenis == "ok":
                m["berhasil"] += 1
            elif jenis in JENIS_TERHITUNG:
                m["gagal_terhitung"] += 1
            else:
                m["ditolak"] += 1
            if info is not None and info.jenis == KUOTA_HARIAN:
                batas = info.batas or int(m.get("batas_terdeteksi") or self.batas_default)
                m["batas_terdeteksi"] = batas
                # Sinkronkan: Google menyatakan kuota habis, jadi anggap seluruh batas terpakai.
                kurang = batas - (m["berhasil"] + m["gagal_terhitung"])
                if kurang > 0:
                    m["gagal_terhitung"] += kurang
                hingga = sekarang + timedelta(seconds=info.retry_detik) if info.retry_detik else \
                    waktu_reset(sekarang).astimezone(ZONA_RESET)
                m["terblokir_hingga"], m["alasan_blokir"] = hingga.isoformat(), KUOTA_HARIAN
            self._simpan()

    def jeda_server(self, model: str, detik: float, sekarang: datetime | None = None) -> None:
        """Tahan analisis baru sebentar setelah server Gemini berulang kali penuh."""
        sekarang = sekarang or datetime.now(ZONA_RESET)
        with self._lock:
            self._rollover(sekarang)
            m = self._model(model)
            if m.get("alasan_blokir") == KUOTA_HARIAN:
                return
            m["terblokir_hingga"] = (sekarang + timedelta(seconds=detik)).isoformat()
            m["alasan_blokir"] = SERVER_SIBUK
            self._simpan()
