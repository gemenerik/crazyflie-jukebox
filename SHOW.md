# Jukebox show

`show.py` plays a list of songs on a group of Crazyflies, over and over,
without anyone at the keyboard. The drones and songs are in `show.toml`: copy
`show.example.toml` to `show.toml` to start one; git ignores `show.toml`.

For every song the show:

- leaves out percussion (drums, cymbals, sound effects): drum hits would play
  as random notes,
- spreads the tracks over the drones so that each plays a similar share of the
  song, splitting big tracks by pitch range (one drone the low notes, another
  the high ones),
- uploads to every drone, starts them together and keeps them in sync,
- waits until every drone reports the end of the song, then pauses and plays
  the next one.

`show.toml` is read again before every song: songs added or changed while the
show runs are played from the next song on.

## Before the show

- **Firmware**: the drones run the jukebox app from `app_jukebox`. Build and
  flash it from that folder:

  ```bash
  cd app_jukebox
  make -j$(nproc)
  cfcli -u radio://0/100/2M/F00D2BEFEA bootload flash --bin stm32-fw=build/cf2.bin
  ```

  (Do this for every drone. A Crazyflie 2.0 needs a cfcli that supports it,
  or `uvx --from cfclient cfloader flash build/cf2.bin stm32-fw -w <uri>`.)
- **Power**: plug every drone into USB, the battery doesn't last a long show.
- **Propellers on**, drones on a flat surface with some room around them.
- **The computer**: keep it on mains power with the lid open. Locking the
  screen is fine; suspending stops the show.

## Running it

From the `crazyflie-jukebox` folder.

Check what every drone will play, without connecting:

```bash
uv run python show.py --plan
```

Run it in the terminal, Ctrl+C to stop:

```bash
uv run python show.py
uv run python show.py --once            # every song once, then stop
uv run python show.py --start nocturne  # start with the song whose file name contains "nocturne"
uv run python show.py --show other.toml # another show file
```

### Running it in the background

To leave it running, start it as a user service. It doesn't depend on the
terminal, keeps running when the screen is locked, and starts again by itself
if it crashes:

```bash
systemd-run --user --unit=jukebox-show --same-dir --collect \
  -p Restart=on-failure -p RestartSec=30 -E PYTHONUNBUFFERED=1 \
  ~/.local/bin/uv run python show.py
```

| What | Command |
|---|---|
| Is it running? | `systemctl --user status jukebox-show` |
| Follow what it plays | `journalctl --user -u jukebox-show -f` |
| Stop it | `systemctl --user stop jukebox-show` |

It stops when you log out (locking is fine).

### Stopping

Stopping the show (Ctrl+C or `systemctl --user stop jukebox-show`) doesn't stop
the song that is playing: the drones have the whole song and play it to the
end. To silence a drone at once, switch it off.

## Adding songs

Put the MIDI file in `songs/` (or any folder) and add it to `show.toml`:

```toml
[[songs]]
file = "songs/my_song.mid"
```

Then check how it is spread: `uv run python show.py --plan`. It lists every
song, what each drone plays (track number, name, instrument, pitch range when a
track is split), how many notes and events, and the tracks left out.

### Choosing tracks and drones yourself

Every setting below is optional, per song. Track numbers are the ones `--plan`
shows.

```toml
[[songs]]
file = "songs/song_a.mid"
exclude = [6]                   # leave out these tracks too (percussion is left out anyway)

[[songs]]
file = "songs/song_b.mid"
tracks = [2, 5, 6]              # only these tracks

[[songs]]
file = "songs/song_c.mid"
assign = [[0], [1, 2], [3, 4]]  # these tracks per drone, in the order of `drones`

[[songs]]
file = "songs/song_d.mid"
strategy = "melodic"            # voice allocation, see `uv run python main.py --list-strategies`
transpose = "octave-clip"       # frequency transformation, same list
```

A song always starts at its first note: silence at the start or end of a MIDI
file is skipped.

`assign` is only used when as many drones play as it lists; with fewer (one is
off), the show spreads the song itself.

Show-wide settings at the top of `show.toml`:

| Setting | Meaning |
|---|---|
| `drones` | the URIs of the drones |
| `pause_s` | seconds of silence between songs |
| `shuffle` | `true` to play the songs in random order |

## What it prints

```text
16:10:55 batteries: F00D2BEFEA 4.19V, F00D2BEFEB 3.91V, F00D2BEFEC 4.16V
16:10:55 ♪ chopin nocturne op9 n2 (3:22) - songs/chopin_nocturne_op9_n2.mid
    F00D2BEFEA:   471 notes,  942 events
        1 upper - 471 notes
    F00D2BEFEB:   387 notes,  782 events
        2 lower [lowest to B3] - 387 notes
    ...
16:10:56 playing on F00D2BEFEA, F00D2BEFEB, F00D2BEFEC
16:14:18 finished after 202s
```

Warnings from the drones (event buffer full, errors) show up with the drone's
name in front.

## When something goes wrong

- **A drone doesn't answer**: the show plays without it, spreading the songs
  over the others, and tries it again before every song. When no drone
  answers, it tries again every 30 seconds.
- **A drone's upload fails, or it doesn't report the end of a song**: it sits
  that song out and is reconnected before the next one.
- **A drone's battery is low** (it reports low power): it sits out until it is
  charged.
- **`WARNING: ... more than 5000 events`** in `--plan`: a drone holds at most
  5000 events (note starts and stops) and stops early. The show spreads songs
  to avoid it; if it still happens, leave out a busy track with `exclude`.
- **A song can't be read**: the show skips it and plays the next one.
- **`show.toml` has a mistake**: the show keeps the songs from before and says
  so; fix the file and it is picked up before the next song.

## Limits

- A drone plays notes from C4 to B7; lower and higher notes are moved by
  octaves into that range (`transpose = "octave-clip"`).
- Motors M1, M2 and M3 share one timer, so they play one pitch at a time
  between them; M4 plays its own. Chords on one drone therefore sound thinner
  than the MIDI, which is why the show spreads notes over drones.
- 5000 events per drone per song.
