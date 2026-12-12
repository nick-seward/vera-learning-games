#!/usr/bin/env python3
"""
Generate pop-free MP3 read-aloud clips for the Spell It to Save It games.

For every word in a week's WORDS list this writes, into spell-itN/audio/ :
    <word>-word.mp3      just the word
    <word>-sentence.mp3  just the example sentence
    <word>-full.mp3      word + 450 ms + sentence + 450 ms + word  (ONE file)

Usage (from the repo root):
    pip install --break-system-packages edge-tts      # also needs ffmpeg + node
    python3 scripts/generate_spell_audio.py 14        # one or more week numbers
    python3 scripts/generate_spell_audio.py 7 8 9 10 11 12 13
    python3 scripts/generate_spell_audio.py 14 --force   # regenerate existing clips

Options: --voice (default en-CA-ClaraNeural) --rate (default -10%) --fallback-voice
If edge-tts cannot be reached, it falls back to gTTS (pip install gTTS) automatically.

How the clips are made pop-free: each TTS clip is trimmed of its own leading/trailing
silence, peak-normalised to -3 dBFS, given a 15 ms fade-in and 40 ms fade-out, then placed
between 50 ms of leading silence and 150 ms of trailing silence. It is encoded as 48 kbps
mono 24 kHz MP3. The "full" clip is built from the same faded cores (never from encoded
MP3s), so there is no double encoding and no hard cut anywhere.
"""
import argparse, asyncio, json, os, re, shutil, subprocess, sys, tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SR = 24000
LEAD_MS, TAIL_MS, GAP_MS = 50, 150, 450
FADE_IN_MS, FADE_OUT_MS = 15, 40
PEAK_DB = -3.0
BITRATE = '48k'


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, **kw)


def load_words(week):
    path = os.path.join(REPO, f'spell-it-week{week}', 'index.html')
    html = open(path, encoding='utf-8').read()
    m = re.search(r'const WORDS = \[.*?\n\];', html, re.S)
    if not m:
        sys.exit(f'{path}: could not find the WORDS array')
    js = m.group(0) + '\nprocess.stdout.write(JSON.stringify(WORDS.map(w => ({word: w.word, sentence: w.sentence}))));'
    out = run(['node', '-e', js]).stdout
    return json.loads(out)


def slug(word):
    return re.sub(r'[^a-z0-9]+', '-', word.lower()).strip('-')


# ---------------------------------------------------------------- TTS
async def _edge(text, voice, rate, out):
    import edge_tts
    last = None
    for attempt in range(4):
        try:
            await edge_tts.Communicate(text, voice, rate=rate).save(out)
            if os.path.getsize(out) > 1000:
                return
        except Exception as e:  # network hiccup, retry
            last = e
        await asyncio.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f'edge-tts failed for {text!r}: {last}')


def tts(text, out, args):
    """Write a raw (unprocessed) MP3 for `text`. Returns the engine name used."""
    if not args.no_edge:
        for voice in (args.voice, args.fallback_voice):
            try:
                asyncio.run(_edge(text, voice, args.rate, out))
                return f'edge-tts/{voice}'
            except Exception as e:
                print(f'  ! edge-tts {voice} failed: {e}', file=sys.stderr)
    from gtts import gTTS  # fallback
    gTTS(text=text, lang='en', tld='ca', slow=False).save(out)
    return 'gTTS'


# ---------------------------------------------------------------- audio processing
def core_wav(raw_mp3, out_wav):
    """Trim silence, mono 24 kHz, peak-normalise to PEAK_DB, fade in/out. Returns duration (s)."""
    trim = ('silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.02,'
            'areverse,silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.02,areverse')
    base = f'aresample={SR},pan=mono|c0=c0,{trim}'
    # pass 1: measure peak
    r = subprocess.run(['ffmpeg', '-hide_banner', '-nostats', '-i', raw_mp3, '-af', base + ',volumedetect',
                        '-f', 'null', '-'], capture_output=True, text=True)
    m = re.search(r'max_volume:\s*(-?[\d.]+) dB', r.stderr)
    gain = PEAK_DB - float(m.group(1)) if m else 0.0
    tmp = out_wav + '.pre.wav'
    run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-i', raw_mp3, '-af',
         f'{base},volume={gain:.2f}dB,alimiter=limit=0.7:level=disabled',
         '-ar', str(SR), '-ac', '1', '-c:a', 'pcm_s16le', tmp])
    dur = float(run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                     '-of', 'default=nw=1:nk=1', tmp]).stdout.strip())
    fo = FADE_OUT_MS / 1000
    run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-i', tmp, '-af',
         f'afade=t=in:d={FADE_IN_MS/1000},afade=t=out:st={max(0, dur - fo):.4f}:d={fo}',
         '-ar', str(SR), '-ac', '1', '-c:a', 'pcm_s16le', out_wav])
    os.remove(tmp)
    return dur


def silence_wav(ms, out_wav):
    run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
         f'anullsrc=r={SR}:cl=mono', '-t', f'{ms/1000:.3f}', '-c:a', 'pcm_s16le', out_wav])


def join_to_mp3(parts, out_mp3, tmpdir):
    """parts: list of wav paths, concatenated and encoded once as 48 kbps mono 24 kHz MP3."""
    lst = os.path.join(tmpdir, 'list.txt')
    with open(lst, 'w') as f:
        for p in parts:
            f.write(f"file '{p}'\n")
    run(['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', lst,
         '-ar', str(SR), '-ac', '1', '-c:a', 'libmp3lame', '-b:a', BITRATE, '-write_xing', '1', out_mp3])


def make_week(week, args):
    words = load_words(week)
    outdir = os.path.join(REPO, f'spell-it-week{week}', 'audio')
    os.makedirs(outdir, exist_ok=True)
    engines = set()
    with tempfile.TemporaryDirectory() as td:
        lead, tail, gap = (os.path.join(td, n) for n in ('lead.wav', 'tail.wav', 'gap.wav'))
        silence_wav(LEAD_MS, lead); silence_wav(TAIL_MS, tail); silence_wav(GAP_MS, gap)
        for i, item in enumerate(words, 1):
            s = slug(item['word'])
            targets = {k: os.path.join(outdir, f'{s}-{k}.mp3') for k in ('word', 'sentence', 'full')}
            if not args.force and all(os.path.exists(p) and os.path.getsize(p) > 1000 for p in targets.values()):
                continue
            print(f'week {week} [{i}/{len(words)}] {item["word"]}', flush=True)
            cores = {}
            for kind, text in (('word', item['word']), ('sentence', item['sentence'])):
                raw = os.path.join(td, f'{s}-{kind}.raw.mp3')
                engines.add(tts(text, raw, args))
                cores[kind] = os.path.join(td, f'{s}-{kind}.core.wav')
                core_wav(raw, cores[kind])
            join_to_mp3([lead, cores['word'], tail], targets['word'], td)
            join_to_mp3([lead, cores['sentence'], tail], targets['sentence'], td)
            join_to_mp3([lead, cores['word'], gap, cores['sentence'], gap, cores['word'], tail], targets['full'], td)
    return engines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('weeks', nargs='+', type=int, help='week numbers, e.g. 14')
    ap.add_argument('--voice', default='en-CA-ClaraNeural')
    ap.add_argument('--fallback-voice', default='en-US-JennyNeural')
    ap.add_argument('--rate', default='-10%')
    ap.add_argument('--force', action='store_true', help='regenerate clips that already exist')
    ap.add_argument('--no-edge', action='store_true', help='skip edge-tts and use gTTS')
    args = ap.parse_args()
    for tool in ('ffmpeg', 'ffprobe', 'node'):
        if not shutil.which(tool):
            sys.exit(f'{tool} is required but not installed')
    for w in args.weeks:
        engines = make_week(w, args)
        print(f'week {w} done' + (f' (engine: {", ".join(sorted(engines))})' if engines else ' (nothing to do)'))


if __name__ == '__main__':
    main()
