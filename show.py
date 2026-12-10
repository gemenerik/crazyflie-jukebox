#!/usr/bin/env python3
"""
Crazyflie Jukebox show: play a list of songs on a group of drones, over and over.

The drones and songs are in a show file (show.toml by default), which is read
again before every song, so songs can be added or changed while the show runs.

For every song the show:
  - leaves out percussion tracks (drums, cymbals, sound effects), and the
    tracks the show file excludes,
  - splits tracks that are too big for one drone by pitch range, and spreads
    the tracks over the drones so that each plays a similar share of the song
    (unless the show file assigns them). The share is counted in events, the
    note starts and stops a drone plays, as a drone holds at most 5000,
  - uploads to every drone, starts them together and keeps them in sync,
  - waits until every drone reports that it finished before the next song.

A drone that stops answering is left out of the songs until it answers again,
and the songs are spread over the drones that remain.

Example usage:
    python show.py --plan               # Print what every drone plays, without connecting
    python show.py                      # Run the show until Ctrl+C
    python show.py --once               # Play every song once, then stop
    python show.py --start nocturne     # Start with the first song whose file contains "nocturne"
"""

import asyncio
import contextlib
import io
import random
import re
import struct
import time
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import tyro

from cflib2 import Crazyflie, LinkContext
from frequency_transformers import get_transformer
from main import MAX_MUSIC_EVENTS, MusicEvent, PacketType
from midi_converter import MidiConverter, MidiNote
from midi_utils import MAX_MOTOR_FREQUENCY_HZ, MIN_MOTOR_FREQUENCY_HZ, get_note_name
from voice_strategies import get_strategy

# MIDI channel 10 (9 counting from 0) is percussion in General MIDI, whatever
# instrument its tracks name
PERCUSSION_CHANNEL = 9
# Tracks on other channels that are percussion or sound effects, by track or
# instrument name
PERCUSSION_NAME = re.compile(
    r"drum|percussion|cymbal|\bkit\b|hi-?hat|snare|kick|\btoms?\b|woodblock|agogo|taiko|"
    r"gunshot|applause|helicopter|seashore|bird tweet|telephone|breath noise|fret noise",
    re.IGNORECASE,
)

# A track with more events than this times a drone's share is split by
# pitch. Each song tries these in turn: from splitting only tracks much too big
# for one drone, to splitting most of them.
SPLIT_ABOVE = [1.2, 1.0, 0.8, 0.6, 0.45, 0.35]
# A plan is good enough when its busiest drone has at most this times the
# events of an even spread (and no more than a drone holds)
BALANCED_WITHIN = 1.25

# How long to wait for a drone to connect, and after a song for drones to report
CONNECT_TIMEOUT_S = 20
FINISH_MARGIN_S = 20
# Seconds to wait before trying again when no drone answers
RETRY_S = 30

# Console lines worth showing
CONSOLE_SHOWN = re.compile(r"WARNING|ERROR|assert|fail|buffer full|New upload", re.IGNORECASE)
# The jukebox pauses the stabilizer during a song, which it then reports
CONSOLE_HIDDEN = re.compile(r"stabilizer loop rate")


def log(message: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {message}", flush=True)


# --- Show file ---------------------------------------------------------------


@dataclass
class Song:
    file: str
    exclude: List[int] = field(default_factory=list)
    tracks: Optional[List[int]] = None
    assign: Optional[List[List[int]]] = None
    strategy: str = "melodic"
    transpose: str = "octave-clip"

    @property
    def title(self) -> str:
        name = Path(self.file).name
        while Path(name).suffix.lower() in (".mid", ".midi"):
            name = Path(name).stem
        return name.replace("_", " ")


@dataclass
class Show:
    drones: List[str]
    songs: List[Song]
    pause_s: float = 5
    shuffle: bool = False


def load_show(path: Path) -> Show:
    """Read a show file, or raise ValueError saying what is wrong with it."""
    with open(path, "rb") as f:
        data = tomllib.load(f)
    unknown = set(data) - {"drones", "songs", "pause_s", "shuffle"}
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    if not data.get("drones"):
        raise ValueError("no drones")
    if not data.get("songs"):
        raise ValueError("no songs")
    songs = []
    for i, entry in enumerate(data["songs"], start=1):
        unknown = set(entry) - {"file", "exclude", "tracks", "assign", "strategy", "transpose"}
        if unknown:
            raise ValueError(f"song {i}: unknown settings: {', '.join(sorted(unknown))}")
        if "file" not in entry:
            raise ValueError(f"song {i}: no file")
        songs.append(Song(**entry))
    return Show(
        drones=list(data["drones"]),
        songs=songs,
        pause_s=float(data.get("pause_s", 5)),
        shuffle=bool(data.get("shuffle", False)),
    )


# --- Planning a song ---------------------------------------------------------


@dataclass
class Part:
    """The notes of one track between two pitches, which one drone plays."""
    track: int
    low: int
    high: int
    notes: int
    events: float  # estimated: the notes times the events per note of the track


@dataclass
class SongPlan:
    song: Song
    duration_s: float
    left_out: List[str]
    parts: Dict[str, List[Part]]
    sequences: Dict[str, List[MusicEvent]]
    warnings: List[str]
    track_names: Dict[int, str]


def is_percussion(track: dict) -> bool:
    if PERCUSSION_CHANNEL in track["channels"]:
        return True
    return bool(PERCUSSION_NAME.search(f"{track['name']} {track['instrument'] or ''}"))


def split_part(part: Part, pitches: Counter, pieces: int, events_per_note: float) -> List[Part]:
    """Split a part into pieces of about as many notes each, by pitch."""
    present = sorted(p for p in pitches if part.low <= p <= part.high)
    pieces = min(pieces, len(present))
    if pieces < 2:
        return [part]
    total = sum(pitches[p] for p in present)
    bounds: List[int] = []
    counted = 0
    for i, pitch in enumerate(present[:-1]):
        counted += pitches[pitch]
        bands_left = pieces - len(bounds) - 1
        if bands_left > 0 and counted >= total * (len(bounds) + 1) / pieces \
                and len(present) - i - 1 >= bands_left:
            bounds.append(pitch)
    lows = [part.low] + [b + 1 for b in bounds]
    highs = bounds + [part.high]
    result = []
    for low, high in zip(lows, highs):
        notes = sum(pitches[p] for p in present if low <= p <= high)
        result.append(Part(part.track, low, high, notes, notes * events_per_note))
    return result


def distribute(
    tracks: List[int],
    pitches: Dict[int, Counter],
    events_per_note: Dict[int, float],
    drones: int,
    split_above: float,
) -> List[List[Part]]:
    """Spread tracks over drones so that each plays about as many events.

    The biggest tracks are split by pitch until there is a part for every drone
    and none has more than split_above times a drone's share. The parts then
    go, biggest first, to the drone with the fewest events so far.
    """
    parts = []
    for t in tracks:
        notes = sum(pitches[t].values())
        if notes:
            parts.append(Part(t, 0, 127, notes, notes * events_per_note[t]))
    if not parts:
        return [[] for _ in range(drones)]
    share = sum(p.events for p in parts) / drones

    def pitch_count(p: Part) -> int:
        return sum(1 for n in pitches[p.track] if p.low <= n <= p.high)

    for _ in range(64):
        splittable = [p for p in parts if pitch_count(p) >= 2]
        if not splittable:
            break
        biggest = max(splittable, key=lambda p: p.events)
        missing = drones - len(parts)
        if missing <= 0 and biggest.events <= split_above * share:
            break
        pieces = max(2, round(biggest.events / share), missing + 1)
        parts.remove(biggest)
        parts.extend(split_part(biggest, pitches[biggest.track], pieces, events_per_note[biggest.track]))

    loads = [0.0] * drones
    bins: List[List[Part]] = [[] for _ in range(drones)]
    for part in sorted(parts, key=lambda p: (-p.events, p.track, p.low)):
        i = min(range(drones), key=lambda d: (loads[d], d))
        bins[i].append(part)
        loads[i] += part.events
    for b in bins:
        b.sort(key=lambda p: (p.track, p.low))
    return bins


def plan_song(song: Song, uris: List[str]) -> SongPlan:
    """Decide which drone plays which notes of a song, and convert them."""
    converter = MidiConverter()
    with contextlib.redirect_stdout(io.StringIO()):
        converter.load_midi(song.file)
    info = {t["index"]: t for t in converter.track_info if t["note_count"] > 0}
    track_names = {}
    for index, t in info.items():
        name = t["name"].strip()
        if t["instrument"]:
            name += f" ({t['instrument']})"
        track_names[index] = name

    warnings = []
    left_out = []
    if song.tracks is not None:
        use = [t for t in song.tracks if t in info]
        missing = [t for t in song.tracks if t not in info]
        if missing:
            warnings.append(f"tracks {missing} don't exist or have no notes")
        left_out = [f"{t} {track_names[t]}" for t in info if t not in use]
    else:
        use = []
        for t in info:
            if t in song.exclude:
                left_out.append(f"{t} {track_names[t]} (excluded)")
            elif is_percussion(info[t]):
                left_out.append(f"{t} {track_names[t]} (percussion)")
            else:
                use.append(t)

    def strategy():
        return get_strategy(song.strategy)

    def transformer():
        return get_transformer(song.transpose, min_hz=MIN_MOTOR_FREQUENCY_HZ, max_hz=MAX_MOTOR_FREQUENCY_HZ)

    # Start at the first note: silence before it isn't worth waiting for
    timelines = {t: converter._build_timeline([t]) for t in use}
    first_ms = min((n.timestamp_ms for t in use for n in timelines[t] if n.is_note_on), default=0)
    timelines = {
        t: [MidiNote(n.timestamp_ms - first_ms, n.note, n.is_note_on, n.channel) for n in timelines[t]]
        for t in use
    }
    pitches = {t: Counter(n.note for n in timelines[t] if n.is_note_on) for t in use}
    # Events per note differ a lot between tracks (short notes, chords that
    # take motors from each other), so they are measured per track
    events_per_note = {
        t: len(converter.convert_timeline(timelines[t], strategy(), transformer())) / max(1, sum(pitches[t].values()))
        for t in use
    }

    def convert(bins: List[List[Part]]) -> Dict[str, List[MusicEvent]]:
        sequences = {}
        for uri, drone_parts in zip(uris, bins):
            if not drone_parts:
                continue
            timeline: List[MidiNote] = []
            for part in drone_parts:
                timeline += [n for n in timelines[part.track] if part.low <= n.note <= part.high]
            timeline.sort(key=lambda n: n.timestamp_ms)
            sequences[uri] = converter.convert_timeline(timeline, strategy(), transformer())
        return sequences

    if song.assign is not None and len(song.assign) == len(uris):
        bins = []
        for tracks in song.assign:
            bins.append([
                Part(t, 0, 127, sum(pitches[t].values()), sum(pitches[t].values()) * events_per_note[t])
                for t in tracks if t in pitches
            ])
        converted = convert(bins)
    else:
        if song.assign is not None:
            warnings.append(
                f"assign has {len(song.assign)} drones but {len(uris)} play: spread automatically"
            )
        # The events of tracks played together on one drone don't simply add
        # up (their chords take motors from each other), so every candidate is
        # converted and counted. The first good enough one is kept: it splits
        # the fewest tracks. Otherwise the one with the least busy busiest drone.
        best = None
        for split_above in SPLIT_ABOVE:
            candidate = distribute(use, pitches, events_per_note, len(uris), split_above)
            sequences = convert(candidate)
            busiest = max((len(s) for s in sequences.values()), default=0)
            even = sum(len(s) for s in sequences.values()) / len(uris)
            if best is None or busiest < best[0]:
                best = (busiest, candidate, sequences)
            if busiest <= MAX_MUSIC_EVENTS and busiest <= BALANCED_WITHIN * even:
                best = (busiest, candidate, sequences)
                break
        _, bins, converted = best

    parts: Dict[str, List[Part]] = {}
    sequences: Dict[str, List[MusicEvent]] = {}
    for uri, drone_parts in zip(uris, bins):
        if uri not in converted:
            continue
        sequence = converted[uri]
        if len(sequence) > MAX_MUSIC_EVENTS:
            kept_s = sum(e.delta_ms for e in sequence[:MAX_MUSIC_EVENTS]) / 1000
            warnings.append(
                f"{short(uri)} has {len(sequence)} events, more than {MAX_MUSIC_EVENTS}: "
                f"it stops after {kept_s:.0f}s"
            )
            sequence = sequence[:MAX_MUSIC_EVENTS]
        for event in sequence:
            if event.delta_ms > 0xFFFF:
                warnings.append(f"{short(uri)} has a {event.delta_ms / 1000:.0f}s rest, shortened to 65s")
                event.delta_ms = 0xFFFF
        parts[uri] = drone_parts
        sequences[uri] = sequence

    duration_s = max((sum(e.delta_ms for e in s) / 1000 for s in sequences.values()), default=0)
    if not sequences:
        warnings.append("no notes to play")
    return SongPlan(song, duration_s, left_out, parts, sequences, warnings, track_names)


def short(uri: str) -> str:
    return uri.rstrip("/").rsplit("/", 1)[-1]


def describe_part(part: Part, plan: SongPlan) -> str:
    text = f"{part.track} {plan.track_names[part.track]}"
    if (part.low, part.high) != (0, 127):
        low = get_note_name(part.low) if part.low > 0 else "lowest"
        high = get_note_name(part.high) if part.high < 127 else "highest"
        text += f" [{low} to {high}]"
    return text


def print_plan(plan: SongPlan) -> None:
    minutes, seconds = divmod(round(plan.duration_s), 60)
    log(f"♪ {plan.song.title} ({minutes}:{seconds:02d}) - {plan.song.file}")
    for uri, parts in plan.parts.items():
        notes = sum(p.notes for p in parts)
        print(f"    {short(uri)}: {notes:5d} notes, {len(plan.sequences[uri]):4d} events")
        for part in parts:
            print(f"        {describe_part(part, plan)} - {part.notes} notes")
    if plan.left_out:
        print(f"    left out: {'; '.join(plan.left_out)}")
    for warning in plan.warnings:
        print(f"    WARNING: {warning}")


# --- Drones ------------------------------------------------------------------


class Drone:
    def __init__(self, uri: str):
        self.uri = uri
        self.name = short(uri)
        self.cf: Optional[Crazyflie] = None
        self.app = None
        self.tasks: List[asyncio.Task] = []
        self.lost = False
        self.finished = asyncio.Event()
        self.vbat: Optional[float] = None
        self.pm_state: Optional[int] = None

    @property
    def ready(self) -> bool:
        # pm.state 3 is low power: the drone is about to shut down
        return self.cf is not None and not self.lost and self.pm_state != 3

    async def connect(self, context: LinkContext) -> None:
        self.cf = await asyncio.wait_for(Crazyflie.connect_from_uri(context, self.uri), CONNECT_TIMEOUT_S)
        self.app = await self.cf.platform().get_app_channel()
        if self.app is None:
            raise RuntimeError("could not get the app channel")
        self.lost = False
        self.tasks = [asyncio.create_task(self._console()), asyncio.create_task(self._battery())]

    async def disconnect(self) -> None:
        for task in self.tasks:
            task.cancel()
        self.tasks = []
        if self.cf is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.cf.disconnect(), 5)
        self.cf = None
        self.app = None

    async def _console(self) -> None:
        console = self.cf.console()
        try:
            while True:
                for line in await console.get_lines():
                    if "Playback finished" in line:
                        self.finished.set()
                    if CONSOLE_SHOWN.search(line) and not CONSOLE_HIDDEN.search(line):
                        log(f"{self.name}: {line.strip()}")
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"{self.name}: console stopped ({e}), reconnecting before the next song")
            self.lost = True

    async def _battery(self) -> None:
        try:
            block = await self.cf.log().create_block()
            await block.add_variable("pm.vbat")
            await block.add_variable("pm.state")
            stream = await block.start(2000)
            while True:
                data = (await stream.next()).data
                self.vbat = data.get("pm.vbat")
                self.pm_state = data.get("pm.state")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"{self.name}: battery log stopped ({e}), reconnecting before the next song")
            self.lost = True

    async def upload(self, sequence: List[MusicEvent]) -> None:
        # Drop packets left over from an earlier song, such as a late ACK
        await self.app.receive()
        self.app.send(struct.pack("<BH", PacketType.PKT_START_UPLOAD, len(sequence)))
        for event in sequence:
            self.app.send(struct.pack("<B", PacketType.PKT_EVENT_DATA) + event.pack())
        self.app.send(struct.pack("<B", PacketType.PKT_END_UPLOAD))

        async def acknowledged() -> None:
            while True:
                for packet in await self.app.receive():
                    if packet and packet[0] == PacketType.PKT_UPLOAD_ACK:
                        return

        await asyncio.wait_for(acknowledged(), 30 + len(sequence) / 50)


async def connect_all(drones: List[Drone], context: LinkContext) -> None:
    """Connect the drones that aren't connected, or were lost."""

    async def connect(drone: Drone) -> None:
        await drone.disconnect()
        try:
            await drone.connect(context)
            log(f"{drone.name}: connected")
        except Exception as e:
            log(f"{drone.name}: doesn't answer ({e or type(e).__name__})")
            await drone.disconnect()

    await asyncio.gather(*[connect(d) for d in drones if d.cf is None or d.lost])


async def keep_in_sync(drones: List[Drone], t0: float, interval_s: float = 0.2, latency_ms: int = 20) -> None:
    """Send the host time to the drones during a song, as main.py does."""
    while True:
        host_us = int((time.monotonic() - t0) * 1e6) + latency_ms * 1000
        packet = struct.pack("<BI", PacketType.PKT_SYNC, host_us)
        for drone in drones:
            with contextlib.suppress(Exception):
                drone.app.send(packet)
        await asyncio.sleep(interval_s)


async def play(plan: SongPlan, drones: Dict[str, Drone]) -> None:
    """Upload a song, play it, and wait until every drone reports it finished."""
    playing = [drones[uri] for uri in plan.sequences]
    results = await asyncio.gather(
        *[d.upload(plan.sequences[d.uri]) for d in playing], return_exceptions=True
    )
    uploaded = []
    for drone, result in zip(playing, results):
        if isinstance(result, BaseException):
            log(f"{drone.name}: upload failed ({result or type(result).__name__}), it sits this song out")
            drone.lost = True
        else:
            uploaded.append(drone)
    if not uploaded:
        return

    # One time base for all drones, then start them together
    await asyncio.gather(
        *[d.cf.param().set("usec.reset", 1) for d in uploaded], return_exceptions=True
    )
    t0 = time.monotonic()
    for drone in uploaded:
        drone.finished.clear()
        drone.app.send(struct.pack("<B", PacketType.PKT_START_PLAYBACK))
    log(f"playing on {', '.join(d.name for d in uploaded)}")

    sync = asyncio.create_task(keep_in_sync(uploaded, t0))
    try:
        await asyncio.wait_for(
            asyncio.gather(*[d.finished.wait() for d in uploaded]),
            plan.duration_s + FINISH_MARGIN_S,
        )
    except asyncio.TimeoutError:
        late = [d for d in uploaded if not d.finished.is_set()]
        log(f"{', '.join(d.name for d in late)} didn't report the end of the song: reconnecting")
        for drone in late:
            drone.lost = True
    finally:
        sync.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sync
    log(f"finished after {time.monotonic() - t0:.0f}s")


# --- The show ----------------------------------------------------------------


@dataclass
class Args:
    """Play a show of songs on Crazyflie jukebox drones, over and over."""

    show: Path = Path("show.toml")
    """Show file with the drones and songs."""

    plan: bool = False
    """Print what every drone plays in every song, without connecting."""

    once: bool = False
    """Play every song once, then stop."""

    start: Optional[str] = None
    """Start with the first song whose file name contains this text."""


def print_all_plans(show: Show) -> None:
    for song in show.songs:
        try:
            print_plan(plan_song(song, show.drones))
        except Exception as e:
            log(f"✗ {song.file}: {e}")
        print()


async def run(args: Args) -> None:
    show = load_show(args.show)
    context = LinkContext()
    drones: Dict[str, Drone] = {}
    position = 0
    if args.start:
        matches = [i for i, s in enumerate(show.songs) if args.start.lower() in s.file.lower()]
        if not matches:
            raise SystemExit(f"No song file contains '{args.start}'")
        position = matches[0]
    played = 0
    order = list(range(len(show.songs)))

    try:
        while True:
            # The show file may have changed since the last song
            try:
                new_show = load_show(args.show)
                if [s.file for s in new_show.songs] != [s.file for s in show.songs]:
                    log(f"show file changed: {len(new_show.songs)} songs")
                show = new_show
            except Exception as e:
                log(f"can't read {args.show} ({e}), keeping the songs from before")

            for uri in show.drones:
                drones.setdefault(uri, Drone(uri))
            for uri in [u for u in drones if u not in show.drones]:
                await drones.pop(uri).disconnect()
            ordered = [drones[uri] for uri in show.drones]

            await connect_all(ordered, context)
            ready = [d for d in ordered if d.ready]
            if not ready:
                log(f"no drone answers, trying again in {RETRY_S}s")
                await asyncio.sleep(RETRY_S)
                continue

            if len(order) != len(show.songs) or position % len(show.songs) == 0 and played > 0 and show.shuffle:
                order = list(range(len(show.songs)))
                if show.shuffle:
                    random.shuffle(order)
            song = show.songs[order[position % len(show.songs)]]
            position += 1

            batteries = ", ".join(
                f"{d.name} {d.vbat:.2f}V" if d.vbat is not None else f"{d.name} ?V" for d in ordered if d.cf
            )
            log(f"batteries: {batteries}")
            try:
                plan = plan_song(song, [d.uri for d in ready])
            except Exception as e:
                log(f"✗ {song.file}: {e}, skipping it")
                continue
            print_plan(plan)
            await play(plan, drones)
            played += 1

            if args.once and played >= len(show.songs):
                log("every song played once")
                return
            await asyncio.sleep(show.pause_s)
    finally:
        await asyncio.gather(*[d.disconnect() for d in drones.values()])


def main() -> None:
    args = tyro.cli(Args)
    if not args.show.exists():
        raise SystemExit(f"No show file {args.show}: copy show.example.toml to it and add your songs")
    if args.plan:
        print_all_plans(load_show(args.show))
        return
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        log("show stopped (a song that is playing plays to its end)")


if __name__ == "__main__":
    main()
