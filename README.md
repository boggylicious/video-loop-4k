# Video Loop 4K · Studio Console

Aplicație desktop (Linux & macOS) cu interfață hardware brushed-aluminum pentru a transforma 1–4 clipuri video scurte (ex. generate cu Google Flow / Veo, Kling, Runway) într-un video 4K UHD care acoperă întreaga durată a unei piese audio — **fără tăieturi vizibile la loop**.

## Funcționalități
- **Loop Seamless (anti-săritură pentru clipuri AI)**:
  - **Crossfade seamless** (`0.75s` / `1s` / `1.5s` / `2s` / `3s`) — taie ciclul în interiorul primului clip și leagă tranzițiile prin `xfade`, astfel încât cusătura de loop dispare complet.
  - **Ping-Pong / Boomerang** (`înainte → înapoi`) — procesat la ≤1080p înainte de upscale 4K, fără cadre duplicate la capete.
  - **Fade prin negru** (`dip to black`) — ideal pentru 2–4 scene complet diferite.
  - **Tăietură simplă** — concatenare directă.
- **Încetinire + Optical Flow**: `50%`, `75%`, `100%` cu interpolare de cadre `minterpolate` și upscale Lanczos la `3840×2160`.
- **Cache inteligent**: fiecare clip procesat și fiecare ciclu seamless sunt salvate în cache și reutilizate instant la re-exporturi cu alte piese sau efecte.
- **Efecte vizuale + Preview 4K**: `Film vechi`, `Film alb-negru`, `Super 8`, `Casetă VHS`, `Televizor vechi`, `Vis / lo-fi` cu 3 intensități (`Ușor`, `Mediu`, `Puternic`).
- **Export rapid**: repetă ciclul prin `stream copy` și muxează audio AAC `320k` cu `+faststart`.

---

## Instalare pe macOS (Apple Silicon & Intel)

Folosește nativ **WKWebView** prin `pywebview` și creează o aplicație standalone **`Video Loop 4K.app`** în `/Applications` (sau `~/Applications` dacă `/Applications` nu are drepturi de scriere):

```bash
git clone https://github.com/boggylicious/video-loop-4k.git
cd video-loop-4k
chmod +x install-mac.sh
./install-mac.sh
```

Apoi deschide **Video Loop 4K** din `/Applications` (sau Spotlight).

> Cerințe: Python 3 + `ffmpeg` (scriptul îl instalează automat prin Homebrew dacă lipsește).

---

## Instalare pe Linux (Fedora / Ubuntu / Arch)

Folosește nativ **GTK3 + WebKit2GTK 4.1**:

```bash
# Fedora:
sudo dnf install ffmpeg python3-gobject webkit2gtk4.1

# Ubuntu / Debian:
sudo apt install ffmpeg python3-gi gir1.2-webkit2-4.1

git clone https://github.com/boggylicious/video-loop-4k.git
cd video-loop-4k
chmod +x install-linux.sh
./install-linux.sh
```

---

## Mod CLI

```bash
LOOP_MODE=crossfade XFADE_DUR=1.5 video-loop-4k --cli piesa.wav 0.5 1 film:1.0 24 output_4k.mp4 clip1.mp4 clip2.mp4
```
