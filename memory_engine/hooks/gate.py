"""Deterministic (no-LLM) retrieval gate for every user message.

This rule table is the source of truth for both the hook path *and* the manual path
(docs/system/hooks.md). Principle: skip only on high-confidence patterns; when in doubt, retrieve.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from ..filesystem import bank_root as _bank_root

# Greetings, acknowledgments, and small talk: messages composed solely of these words are skipped.
ACK = frozenset('''
halo hallo hai hay hi hello hey hei pagi siang sore malam selamat met
morning afternoon evening
makasih makasi makasiih mksh trims terima kasih thanks thank thx ty you u
ok oke okay okey okee okeh okk sip sipp siap mantap mantab mantul keren nice good great cool sure
wkwk wkwkwk wkwkwkwk haha hahaha hehe hihi lol
ya yaa iya iyaa iyup y yep yes yup yoi betul benar bener
nggak ngga gak ga enggak engga tidak no nope
done beres noted paham ngerti mengerti got understood oh ooh oalah ohh hmm hm hmmm sudah udah dah
bagus setuju sepakat agreed aman
'''.split())
# Filler words that do not change the nature of a greeting or follow-up.
FILLER = frozenset('''
dong deh aja saja kok sih nih ini itu ya yah kak bro bang mas mbak bos
ah eh nah tuh lah kan pun juga banget sekali banyak usah lagi very much so
please just now also really it
'''.split())
# Commands to continue an existing conversational flow already in context.
FOLLOW = frozenset('''
lanjut lanjutkan lanjutin terus teruskan continue go next proceed gas gass gaskan
kerjakan kerjain eksekusi jalankan jalanin coba cobain mulai mulailah
execute run start try resume
yang tadi gimana bagaimana berikutnya selanjutnya again retry ulang ulangi
'''.split())
# Function words and generic request verbs: never evidence that a memory record is relevant.
FUNCTION = frozenset('''
dan atau yang di ke dari untuk buat bagi dengan sama pada dalam oleh tentang soal ada adalah ialah
akan bisa dapat boleh sudah belum masih sedang mau ingin pengen perlu harus jangan
apa apakah gimana kenapa mengapa siapa kapan mana dimana berapa
aku saya gue gw kamu kau anda kita kami mereka dia tadi nanti dulu sekarang
kalau kalo jika bila tapi tetapi namun karena sebab supaya agar biar hal cara seperti kayak
semua setiap tiap tanpa bukan cuma hanya sangat lebih paling kurang cukup terlalu agak
sekalian sambil lalu kemudian setelah sebelum sesudah sampai hingga per antara
tolong mohon minta bantu cek lihat liat kasih beri berikan buatkan bikin bikinin pakai pake gunakan
jelaskan tunjukkan tampilkan diskusikan bahas jadi jadinya nya butir poin nomor langkah bagian yg dgn utk
the a an and or of to in on at for with by from about as is are was were be been am do does did
have has had can could should would will may might must its this that these those there here
what how why which who when where i me my you your we our they them he she not if then than but
because let make use using show tell give get see check
'''.split())
STOPWORDS = ACK | FILLER | FOLLOW | FUNCTION
SHORT_NUMBER = re.compile(r'\d{1,2}')
TICKET_REF = re.compile(r'#\d+')
# Time/schedule cues: load Router (effective schedule + relevant tasks).
# Avoid generic single tokens ('ini', 'hari', 'jam', 'nanti', 'tadi', 'pagi', 'siang', 'sore', 'malam',
# 'tugas', 'agenda', 'rencana', 'kegiatan') so ordinary technical phrasing ("jalankan agenda 5",
# "tugas utama") does not trigger temporal false positives; use TEMPORAL_PHRASES / TEMPORAL_RE
# for time and academic phrases.
TEMPORAL = frozenset('''
besok lusa kemarin
jadwal kuliah kelas praktikum deadline tenggat ujian uts uas kuis quiz pengumpulan
pekan rutinitas libur
senin selasa rabu kamis jumat jum'at sabtu minggu
today tomorrow tonight yesterday schedule deadline
class lecture exam midterm final assignment homework
week routine holiday
monday tuesday wednesday thursday friday saturday sunday
'''.split())
TEMPORAL_PHRASES = (
    'hari ini', 'minggu ini', 'pekan ini', 'minggu depan', 'pekan depan', 'bulan ini', 'bulan depan',
    'nanti pagi', 'nanti siang', 'nanti sore', 'nanti malam',
    'tadi pagi', 'tadi siang', 'tadi sore', 'tadi malam',
    'besok pagi', 'besok siang', 'besok sore', 'besok malam',
    'pagi ini', 'siang ini', 'sore ini', 'malam ini',
    'jam berapa', 'pukul berapa', 'hari apa', 'tanggal berapa',
    'tugas kuliah', 'tugas praktikum', 'tugas hari', 'tugas minggu', 'tugas besok', 'ada tugas', 'deadline tugas',
    'agenda hari', 'agenda minggu', 'agenda besok', 'agenda pekan',
    'rencana hari', 'rencana minggu', 'rencana besok',
    'kegiatan hari', 'kegiatan minggu', 'kegiatan besok',
    'this week', 'next week', 'this month', 'next month',
    'this morning', 'this afternoon', 'this evening',
    'what time', 'what day', 'due date',
)
TEMPORAL_RE = re.compile(r'\b(?:jam|pukul)\s+\d{1,2}\b|\bat\s+\d{1,2}(?::\d{2}|\s*(?:am|pm))\b')
AGGREGATE = re.compile(
    r'\b(agenda|rencana|jadwal|kegiatan|tugas|rekap|ringkasan|review)\b.{0,24}'
    r'\b(hari ini|besok|minggu ini|pekan ini|minggu depan|seharian)\b'
    r'|\bapa (aja|saja)\b.{0,16}\b(hari ini|besok|minggu ini)\b'
    r'|\b(schedule|plan|tasks|agenda|summary|recap|review)\b.{0,24}'
    r'\b(today|tomorrow|this week|next week|all day)\b')
WORD = re.compile(r"[\w']+", re.UNICODE)
SLASH = re.compile(r'^\s*/[\w-]+\s*')
MAX_QUERY_CHARS = 500
_ALIAS_CACHE: dict[str, tuple[tuple, frozenset[str]]] = {}


def _owner_fillers(root: Path | None = None) -> frozenset[str]:
    """Load owner aliases from facts/identity so greetings like 'hello <name>' are recognized as ack."""
    target = (Path(root) if root is not None else _bank_root()) / 'facts/identity'
    key = str(target)
    try:
        dir_mtime = target.stat().st_mtime_ns
        md_files = sorted(target.glob('*.md'))
        stamp = (dir_mtime, tuple((md.name, md.stat().st_mtime_ns) for md in md_files))
    except OSError:
        stamp = (-1, ())
        md_files = []
    cached = _ALIAS_CACHE.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    tokens: set[str] = set()
    env_owner = os.environ.get('MYSELF_OWNER_NAME', '')
    if env_owner:
        tokens.update(w.casefold() for w in WORD.findall(env_owner))
    if stamp[0] != -1:
        parsed_metas: list[dict] = []
        superseded_ids: set[str] = set()
        for md in md_files:
            try:
                raw = md.read_text(encoding='utf-8')
                if not raw.startswith('---\n'):
                    continue
                meta = json.loads(raw.split('---\n', 2)[1])
                if not isinstance(meta, dict):
                    continue
                if meta.get('supersedes'):
                    superseded_ids.add(str(meta['supersedes']))
                if meta.get('status') == 'active':
                    parsed_metas.append(meta)
            except (OSError, ValueError, IndexError):
                continue
        for meta in parsed_metas:
            if str(meta.get('id') or '') in superseded_ids:
                continue
            for alias in meta.get('aliases') or []:
                words = WORD.findall(str(alias).casefold())
                if len(words) == 1:
                    tokens.add(words[0])
    result = frozenset(tokens)
    _ALIAS_CACHE[key] = (stamp, result)
    return result


@dataclass(frozen=True)
class Decision:
    level: str
    reason: str
    memory_limit: int = 5
    budget_bytes: int = 6000
    day_offset: int = 0


def _day_offset(words: set[str], text: str) -> int:
    if 'lusa' in words or 'day after tomorrow' in text:
        return 2
    if ('besok' in words or 'tomorrow' in words) and 'hari ini' not in text and 'today' not in words:
        return 1
    return 0


def normalize(prompt: str) -> str:
    text = SLASH.sub('', prompt or '', count=1)
    return ' '.join(text.casefold().split())


def query_text(prompt: str) -> str:
    """Retrieval query: strips slash commands/overrides and caps length so pasted logs do not pollute search."""
    text = SLASH.sub('', prompt or '', count=1)
    text = re.sub(r'#(nomem|mem|deep)\b', ' ', text, flags=re.I)
    return ' '.join(text.split())[:MAX_QUERY_CHARS]


def is_content_word(word: str) -> bool:
    return word not in STOPWORDS and not SHORT_NUMBER.fullmatch(word)


def retrieval_query(prompt: str) -> str:
    """Memory search query: query_text without chunks made only of stopwords or 1-2 digit numbers."""
    kept = [chunk for chunk in query_text(prompt).split()
            if TICKET_REF.search(chunk) or any(is_content_word(w) for w in WORD.findall(chunk.casefold()))]
    return ' '.join(kept)


def decide(prompt: str, turn_index: int = 0, *, env=None, root: Path | None = None) -> Decision:
    """``turn_index`` = number of previous user turns in this session (0 = first message)."""
    env = os.environ if env is None else env
    if env.get('MYSELF_HOOKS', '').strip().casefold() in ('off', '0', 'false', 'no'):
        return Decision('off', 'disabled')
    if env.get('MYSELF_SESSION_ROLE', '').strip().casefold() == 'child':
        return Decision('child', 'child-session')
    raw = prompt or ''
    if raw.lstrip().startswith('<task-notification>'):
        return Decision('skip', 'task-notification')
    lowered = raw.casefold()
    if re.search(r'#nomem\b', lowered):
        return Decision('skip', 'override-nomem')
    if re.search(r'#(mem|deep)\b', lowered):
        return Decision('full', 'override-deep', memory_limit=8, budget_bytes=12000)
    text = normalize(raw)
    words = WORD.findall(text)
    if not words:
        return Decision('skip', 'empty')
    vocabulary = set(words)
    filler = FILLER | _owner_fillers(root)
    if len(words) <= 6 and vocabulary <= (ACK | filler):
        return Decision('skip', 'ack')
    if len(words) <= 6 and vocabulary <= (ACK | filler | FOLLOW) and vocabulary & FOLLOW:
        if turn_index > 0:
            return Decision('skip', 'followup')
        return Decision('focused', 'resume-first-turn')
    offset = _day_offset(vocabulary, text)
    if AGGREGATE.search(text):
        return Decision('full', 'aggregate', budget_bytes=12000, day_offset=offset)
    if vocabulary & TEMPORAL or any(phrase in text for phrase in TEMPORAL_PHRASES) or TEMPORAL_RE.search(text):
        return Decision('focused', 'temporal', day_offset=offset)
    if turn_index == 0:
        return Decision('focused', 'first-turn')
    if not TICKET_REF.search(text) and not any(is_content_word(w) for w in words if w not in filler):
        return Decision('skip', 'no-content')
    return Decision('memory-only', 'default', memory_limit=4)
