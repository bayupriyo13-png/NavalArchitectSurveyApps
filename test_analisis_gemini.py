"""Uji offline: rantai cadangan, konfigurasi terkunci, dan verifikasi jumlah.

Menjalankan: python -m pytest test_analisis_gemini.py
"""

from types import SimpleNamespace

import pytest

import analisis_gemini as a
from kuota_gemini import KUNCI_API, AnalisisGagal, CatatanAnalisis, PencatatKuota

UTAMA, KEDUA, LITE = a.DAFTAR_MODEL
JSON_KOSONG = '{"item": [], "temuan": [], "data_perlu_verifikasi": []}'


class Galat(Exception):
    def __init__(self, code, teks=""):
        super().__init__(f"{code} {teks}")
        self.code = code


class KlienTiruan:
    """`naskah` memetakan model ke daftar jawaban: teks JSON atau exception."""

    def __init__(self, naskah):
        self.naskah = {m: list(j) for m, j in naskah.items()}
        self.panggilan = []
        self.models = self

    def generate_content(self, model, contents, config):
        self.panggilan.append((model, config))
        jawaban = self.naskah[model].pop(0)
        if isinstance(jawaban, Exception):
            raise jawaban
        return SimpleNamespace(text=jawaban, usage_metadata=None)

    @property
    def urutan(self):
        return [m for m, _ in self.panggilan]


@pytest.fixture
def jeda(monkeypatch):
    daftar = []
    monkeypatch.setattr(a.time, "sleep", daftar.append)
    return daftar


@pytest.fixture
def pencatat(tmp_path):
    return PencatatKuota(tmp_path / "kuota.json", 20)


def panggil(klien, pencatat, **kw):
    catatan = CatatanAnalisis(berhasil=False)
    _, model = a.panggil_dengan_fallback(klien, ["x"], a.HasilPencocokan, pencatat, catatan, "Tahap 2", **kw)
    return model, catatan


def test_pindah_model_setelah_dua_percobaan(jeda, pencatat):
    klien = KlienTiruan({
        UTAMA: [Galat(503, "UNAVAILABLE"), Galat(429, "RESOURCE_EXHAUSTED")],
        KEDUA: [TimeoutError("timed out"), Galat(503)],
        LITE: [JSON_KOSONG],
    })
    model, catatan = panggil(klien, pencatat)
    assert klien.urutan == [UTAMA, UTAMA, KEDUA, KEDUA, LITE]
    assert jeda == [2, 4, 2, 4]
    assert model == LITE and catatan.model_aktif == {"Tahap 2": LITE}


def test_konfigurasi_identik_di_semua_model(jeda, pencatat):
    klien = KlienTiruan({UTAMA: [Galat(503)] * 2, KEDUA: [Galat(503)] * 2, LITE: [JSON_KOSONG]})
    panggil(klien, pencatat)
    konfigurasi = [c for _, c in klien.panggilan]
    assert all(c == konfigurasi[0] for c in konfigurasi)
    assert konfigurasi[0].temperature == 0.0 and konfigurasi[0].response_schema is a.HasilPencocokan


def test_kuota_harian_langsung_pindah_dan_diingat(jeda, pencatat):
    habis = Galat(429, "RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProject")
    klien = KlienTiruan({UTAMA: [habis], KEDUA: [JSON_KOSONG, JSON_KOSONG]})
    assert panggil(klien, pencatat)[0] == KEDUA
    assert panggil(klien, pencatat)[0] == KEDUA
    assert klien.urutan == [UTAMA, KEDUA, KEDUA] and jeda == []


def test_json_terpotong_pindah_model(jeda, pencatat):
    klien = KlienTiruan({UTAMA: ['{"item": ['], KEDUA: [JSON_KOSONG]})
    assert panggil(klien, pencatat)[0] == KEDUA


def test_kunci_api_salah_langsung_berhenti(jeda, pencatat):
    klien = KlienTiruan({UTAMA: [Galat(403, "PERMISSION_DENIED")]})
    with pytest.raises(AnalisisGagal) as gagal:
        panggil(klien, pencatat)
    assert gagal.value.info.jenis == KUNCI_API and klien.urutan == [UTAMA]


def test_semua_model_gagal(jeda, pencatat):
    klien = KlienTiruan({m: [Galat(503)] * 2 for m in a.DAFTAR_MODEL})
    with pytest.raises(AnalisisGagal):
        panggil(klien, pencatat)
    assert len(klien.panggilan) == 6


def test_model_yang_berhasil_didahulukan(jeda, pencatat):
    klien = KlienTiruan({LITE: [JSON_KOSONG]})
    assert panggil(klien, pencatat, model_awal=LITE)[0] == LITE


def item(kategori="PELAMPUNG_PENOLONG", x=0, tercetak=0, baca="JELAS"):
    return a.ItemTerlihat(
        kategori=kategori, label="LB", halaman=1, titik_y=100, titik_x=x, dek="", ruangan="Dek utama",
        nomor_gading="12", posisi_memanjang="HALUAN", posisi_melintang="KIRI",
        jumlah_tercetak=tercetak, keterbacaan=baca,
    )


def test_hitung_item():
    hasil = a.hitung_item([
        item(x=100), item(x=102), item(x=300), item(x=500, baca="BURAM"),  # x=102 duplikat x=100
        item("JAKET_PENOLONG", x=10, tercetak=40), item("JAKET_PENOLONG", x=900, tercetak=35),
    ])
    assert hasil["PELAMPUNG_PENOLONG"] == a.HasilHitung(jelas=2, buram=1)
    assert hasil["JAKET_PENOLONG"].total == 75


@pytest.mark.parametrize("jelas, buram, status", [
    (6, 0, "MEMENUHI"), (4, 2, "PERLU VERIFIKASI"), (4, 1, "KURANG"), (0, 0, "TIDAK TERLIHAT"),
])
def test_status_verifikasi(jelas, buram, status):
    daftar = [item(x=n * 50, baca="JELAS" if n < jelas else "BURAM") for n in range(jelas + buram)]
    baris, = a.verifikasi_jumlah(daftar, {"PELAMPUNG_PENOLONG": a.Ambang(6, "uji")})
    assert baris.status == status


def test_selisih_dengan_legend_perlu_verifikasi():
    legend = [a.BarisLegend(simbol="o", keterangan="LIFEBUOY", kategori="PELAMPUNG_PENOLONG",
                            jumlah_tercetak=8, halaman=1, keterbacaan="JELAS")]
    daftar = [item(x=n * 50) for n in range(6)]
    baris, = a.verifikasi_jumlah(daftar, {"PELAMPUNG_PENOLONG": a.Ambang(6, "uji")}, legend)
    assert baris.status == "PERLU VERIFIKASI"


@pytest.mark.parametrize("standar, jenis, loa, minimum", [
    ("NCVS", "Penumpang", 14.9, 4), ("NCVS", "Penumpang", 15, 6), ("NCVS", "Penumpang", 60, 12),
    ("NCVS", "Barang", 59.9, 6), ("NCVS", "Penangkap ikan", 24, 4), ("HSC", "Penumpang", 25, 6),
    ("KLM", "Barang", 30, 2),
])
def test_ambang_pelampung(standar, jenis, loa, minimum):
    assert a.ambang_bawaan(standar, jenis, loa)["PELAMPUNG_PENOLONG"].minimum == minimum


def test_ambang_jaket_dibulatkan_ke_atas():
    assert a.ambang_bawaan("NCVS", "Penumpang", 30, pelayar=71)["JAKET_PENOLONG"].minimum == 75
    assert "JAKET_PENOLONG" not in a.ambang_bawaan("NCVS", "Penumpang", 30)


def test_rujukan_aturan_karangan_ditandai():
    temuan = a.Temuan(
        id_aturan="SOLAS II-2 Reg 10", prioritas="TINGGI", status="TIDAK SESUAI", uraian="", halaman=1, ruangan="",
        nomor_gading="", posisi_memanjang="HALUAN", posisi_melintang="KIRI", risiko="", rekomendasi="",
    )
    hasil = a.HasilPencocokan(item=[], temuan=[temuan], data_perlu_verifikasi=[])
    a.tandai_rujukan_tak_dikenal(hasil, [a.SumberAturan("ncvs.pdf", {"ncvs.pdf#h1": "..."})])
    assert hasil.temuan[0].status == a.PERLU_VERIFIKASI


def test_aturan_markdown_dipotong_per_pasal():
    md = "# Judul\nNomor 1\n## BAB I (Pasal 1\u20132)\n\n---\n### Bagian A (Pasal 1)\nisi a\n### 3. Tabel X\nisi b\n"
    sumber = a.siapkan_aturan_markdown("x.md", md.encode(), [])
    assert list(sumber.potongan) == ["x.md#Judul", "x.md#Pasal 1", "x.md#Tabel X"]
    assert sumber.pdf is None and "isi a" in sumber.potongan["x.md#Pasal 1"]


def test_ambang_kapal_tradisional():
    ambang = a.ambang_bawaan("Penumpang Tradisional", "Penumpang", 20, pelayar=50)
    assert ambang["JAKET_PENOLONG"].minimum == 63 and ambang["APAR"].minimum == 3


@pytest.mark.parametrize("label, tercetak, jumlah", [
    ("LR 25P", 25, 1), ("FE 9 KG", 9, 1), ("LR 25 ORANG", 25, 1), ("LJ x 40", 40, 40), ("LB", 0, 1),
    ("LR 25P x 2", 2, 2),
])
def test_kapasitas_bukan_jumlah(label, tercetak, jumlah):
    satu = item(tercetak=tercetak)
    satu.label = label
    assert a.jumlah_satu_item(satu) == jumlah


@pytest.mark.parametrize("standar, jenis, ada", [
    ("Kapal Layar Motor (KLM)", ("Penumpang",), True),
    ("Kapal Layar Motor (KLM)", ("Barang", "PASSENGER SHIP"), True),
    ("Kapal Layar Motor (KLM)", ("Barang", "CARGO SHIP"), False),
    ("NCVS", ("Penumpang",), False),
])
def test_peringatan_klm_untuk_kapal_penumpang(standar, jenis, ada):
    assert bool(a.peringatan_lingkup(standar, *jenis)) is ada
