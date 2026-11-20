// Desk Buddy — Lump frame player.
// Plays the hand-drawn frames baked from design/lump.html (tools/export_frames.py -> data/lump.bin).
// The frames live in their own flash partition ("lump"), not in the program, so the art and the
// program can each be updated over Wi-Fi on their own (tools/ota.py; see "Updates" below).
// The previous Vec firmware lives in archive/vec_main.cpp.
//
// Moods loop (idle, working, alert, done, waiting, longhaul, night). Changing mood always plays
// the hand-drawn transition; events (fidgets, oops, hello, tap) play once and return to their mood.
//
// Serial protocol (115200, newline-terminated), answered with "ok ..." or "err ...":
//   s <mood>          head to a mood: idle working alert done waiting longhaul night
//   s demo            showcase every mood and event on a loop
//   e <event>         play an event: fidget_toss fidget_twitch fidget_bubble oops hello tap
//                     ("tap" plays a random gag for the current mood: electric shock, ring of fire,
//                      wolf howl, accordion, anvil, disco, face on the glass, banana peel, balloon pop,
//                      sneeze, mooning, cartoon bomb; at night the late-night startle; during a meeting
//                      countdown or alarm, meeting prep)
//   p <0|1>           meeting countdown running (the bridge sends it): taps play meeting prep
//   o <working> <waiting> <unseen>   corner extras: counts of sessions working, waiting on you,
//                     and finished-but-not-looked-at (drawn over the animation)
//   c <RRGGBB>        body colour (fades over ~1 s); default Tangerine FF7A45
//   i                 motion sensor stats: peak jolt in the last few seconds, taps seen, threshold
//   T <g>             tap sensitivity: jolt (in g) that counts as a tap (default 0.35)
//   h <secs>          heartbeat from the bridge, with the local time of day (seconds since midnight);
//                     no reply. Any command counts as hearing from the bridge.
//   ?                 report state
//   W                 Wi-Fi status: connected or not, IP, signal, where the clock comes from
//   w <ssid>\t<password>\t<token>\t<tz>   save Wi-Fi details (USB only; tools/wifi_setup.py
//                     sends this so the password never passes through the bridge or its log),
//                     then restart. "w" alone forgets them.
// The board prints "tap" when the glass is tapped (and giggles itself when that makes sense).
// It prints "gag tap_<gag>_<mood>" the moment a gag starts playing (the bridge plays its sound in step).
//
// On his own: with no word from the bridge for a minute (or since boot) he's "offline": he
// drops what he was showing, idles and fidgets (asleep at night if a heartbeat ever told him the
// time), and shows a small unplugged-cable mark in the bottom-right corner. Just powered from a
// charger, he lives like this. When the bridge speaks again he prints "resync" so it resends.
//
// Wi-Fi (once set up): he joins your network as lump.local and takes the same commands over TCP
// port 4210, so the bridge can drive him without a USB data cable. A connection must start with
// "k <token>" (the pairing token from setup) or it's dropped. Replies go to USB and to the
// network client. He also sets his clock from the internet, so he sleeps at night on his own.
//
// Updates over Wi-Fi (tools/ota.py does all this): a small web server on port 80, every request
// carrying the pairing token in X-Lump-Token.
//   GET  /info?app_len=N&art_len=M   SHA-256 of the first N bytes of the running program and the
//                                    first M bytes of the art, so the uploader sends only what changed
//   POST /update/app                 new firmware.bin (application/octet-stream, X-Lump-MD5 checked),
//                                    written to the other program slot, then restart into it
//   POST /update/art                 new lump.bin (X-Lump-Sha256 checked) into the art partition, then restart
// While an update streams in he shows a progress bar instead of animating. If the art is missing or
// bad he says so on screen but keeps Wi-Fi and updates working, so it can be fixed without a cable.
// On its own the device also: fidgets every minute or so while asleep, escalates "alert" to
// "waiting" after 45 s, slides "working" into "longhaul" after 10 min, and dims at night.

#include <Arduino.h>
#include <LovyanGFX.hpp>
#include <Wire.h>
#include <WiFi.h>
#include <ESPmDNS.h>
#include <Preferences.h>
#include <time.h>
#include <stdarg.h>
#include <WebServer.h>
#include <Update.h>
#include <esp_partition.h>
#include <esp_ota_ops.h>
#include "mbedtls/sha256.h"
#include "display_config.h"

constexpr int PIN_SCLK = 40, PIN_MOSI = 41, PIN_DC = 38, PIN_CS = 39, PIN_RST = 42, PIN_BL = 20;
constexpr uint8_t PRISM_ROTATION = DISPLAY_ROTATION;  // setRotation 0-7 from display.orientation; 4-7 are mirrored
constexpr uint32_t ESCALATE_MS = 45000, LONGHAUL_MS = 10UL * 60 * 1000;
constexpr uint8_t BL_DAY = 255, BL_NIGHT = 70;
constexpr uint32_t HOST_TIMEOUT_MS = 60000;    // bridge heartbeats every 15 s
constexpr uint32_t OFFLINE_MARK_AFTER_MS = 8000;  // at boot, give the bridge a moment before showing the mark
constexpr uint8_t NIGHT_FROM = 0, NIGHT_UNTIL = 8;   // midnight to 8am; matches the bridge

class LGFX : public lgfx::LGFX_Device {
  lgfx::Panel_ST7789 panel;
  lgfx::Bus_SPI bus;
 public:
  LGFX() {
    auto b = bus.config();
    b.spi_host = SPI2_HOST; b.spi_mode = 0; b.freq_write = 80000000;
    b.pin_sclk = PIN_SCLK; b.pin_mosi = PIN_MOSI; b.pin_miso = -1; b.pin_dc = PIN_DC;
    b.dma_channel = SPI_DMA_CH_AUTO;
    bus.config(b); panel.setBus(&bus);
    auto p = panel.config();
    p.pin_cs = PIN_CS; p.pin_rst = PIN_RST; p.pin_busy = -1;
    p.panel_width = DISPLAY_WIDTH; p.panel_height = DISPLAY_HEIGHT; p.memory_width = DISPLAY_WIDTH; p.memory_height = 320;
    p.invert = true; p.readable = false;
    panel.config(p); setPanel(&panel);
  }
};
static LGFX tft;
static LGFX_Sprite fb(&tft);

// ---------- animation data: the "lump" flash partition, memory-mapped ----------
static const esp_partition_t* artPart = nullptr;
static const uint8_t* art = nullptr;            // mapped start of the partition
static size_t artSize = 0;                      // mapped length (the whole partition)
static esp_partition_mmap_handle_t artMap;
static bool mapArt() {
  artPart = esp_partition_find_first(ESP_PARTITION_TYPE_DATA, (esp_partition_subtype_t)0x40, "lump");
  if (!artPart) return false;
  const void* ptr = nullptr;
  if (esp_partition_mmap(artPart, 0, artPart->size, ESP_PARTITION_MMAP_DATA, &ptr, &artMap) != ESP_OK) return false;
  art = (const uint8_t*)ptr; artSize = artPart->size;
  return true;
}

constexpr int MAX_MOODS = 12, MAX_SEQ = 250;
enum Kind : uint8_t { LOOP = 0, TRANS = 1, EVENT = 2 };
struct Anim {
  uint16_t nFrames = 0; uint8_t fps = 24, nMoods = 0, nSeqs = 0;
  uint8_t base[MAX_MOODS]; String moodName[MAX_MOODS];
  uint8_t kind[MAX_SEQ], from[MAX_SEQ], to[MAX_SEQ]; uint16_t len[MAX_SEQ]; const uint8_t* seq[MAX_SEQ]; String name[MAX_SEQ];
  int8_t loopOf[MAX_MOODS], transOf[MAX_MOODS][MAX_MOODS];
  const uint8_t* offsets; const uint8_t* data;
  bool ok = false;
} A;

static inline uint16_t rd16(const uint8_t* p) { return p[0] | (p[1] << 8); }
static inline uint32_t rd32(const uint8_t* p) { return p[0] | (p[1] << 8) | (p[2] << 16) | (uint32_t(p[3]) << 24); }
static String rdStr(const uint8_t*& p) { int n = *p++; String s; s.reserve(n); for (int i = 0; i < n; i++) s += char(p[i]); p += n; return s; }

// Every read is bounds-checked against the partition: half-written or garbage art must fail
// cleanly (and leave Wi-Fi updates working), never crash.
static bool parseAnim() {
  if (!art || artSize < 16) return false;
  const uint8_t* p = art; const uint8_t* end = art + artSize;
  auto room = [&](size_t n) { return size_t(end - p) >= n; };
  if (memcmp(p, "LUMP", 4) != 0) return false;
  p += 4;
  if (rd16(p) != 3) return false; p += 2;
  A.nFrames = rd16(p); p += 2;
  A.nMoods = *p++; A.fps = *p++;
  if (A.nMoods > MAX_MOODS) return false;
  for (int m = 0; m < A.nMoods; m++) {
    if (!room(2) || !room(2 + p[1])) return false;
    A.base[m] = *p++; A.moodName[m] = rdStr(p); A.loopOf[m] = -1;
    if (A.base[m] >= A.nMoods) return false;
  }
  memset(A.transOf, -1, sizeof(A.transOf));
  if (!room(1)) return false;
  A.nSeqs = *p++;
  if (A.nSeqs > MAX_SEQ) return false;
  for (int i = 0; i < A.nSeqs; i++) {
    if (!room(4) || !room(4 + p[3] + 2)) return false;
    A.kind[i] = p[0]; A.from[i] = p[1]; A.to[i] = p[2]; p += 3;
    if (A.from[i] >= A.nMoods || A.to[i] >= A.nMoods) return false;
    A.name[i] = rdStr(p);
    A.len[i] = rd16(p); p += 2;
    if (!A.len[i] || !room(size_t(A.len[i]) * 2)) return false;
    A.seq[i] = p; p += A.len[i] * 2;
    for (int k = 0; k < A.len[i]; k++) if (rd16(A.seq[i] + 2 * k) >= A.nFrames) return false;
    if (A.kind[i] == LOOP) A.loopOf[A.from[i]] = i;
    else if (A.kind[i] == TRANS) A.transOf[A.from[i]][A.to[i]] = i;
  }
  for (int m = 0; m < A.nMoods; m++) if (A.loopOf[m] < 0) return false;
  if (!room(size_t(A.nFrames) * 4)) return false;
  A.offsets = p; p += A.nFrames * 4;
  A.data = p;
  for (int f = 0; f < A.nFrames; f++) if (rd32(A.offsets + 4 * f) >= size_t(end - A.data)) return false;
  return A.ok = true;
}
static int moodIndex(const String& n) { for (int m = 0; m < A.nMoods; m++) if (A.moodName[m] == n) return m; return -1; }
static int eventIndex(const String& n) { for (int i = 0; i < A.nSeqs; i++) if (A.kind[i] == EVENT && A.name[i] == n) return i; return -1; }

// ---------- body colour ----------
// Frames are exported with his body in pure magenta (FF00FF), the only colour besides the cream
// line (FFF1DC) and black (props with their own colour, like the yellow banana, are left alone). Every pixel is some mix  alpha*magenta + beta*cream  (plus black), and
// since magenta has no green, beta = G/241 and alpha = R/255 - beta. Swapping magenta for the
// current body colour recolours the fill, its soft edges, the tongue and the blanket alike.
static float tintR = 255, tintG = 122, tintB = 69;        // current (fading) colour, Tangerine
static float goalR = 255, goalG = 122, goalB = 69;        // colour we're fading to
static inline uint16_t sw16(uint16_t v) { return (v >> 8) | (v << 8); }
static uint16_t recolor(uint16_t stored) {               // stored = byte-swapped RGB565
  if (!ART_BODY_TINT) return stored;
  uint16_t v = sw16(stored);
  int r = (v >> 11) << 3, g = ((v >> 5) & 63) << 2, b = (v & 31) << 3;
  if (r < 8 && g < 8 && b < 8) return stored;            // black stays black
  float beta = g / 241.f, alpha = r / 255.f - beta;
  if (alpha <= 0.02f) return stored;                     // pure line colour: unchanged
  if (b < alpha * 255 + beta * 220 - 48) return stored;  // a real colour (the yellow banana): keep it
  int nr = min(255, int(alpha * tintR + beta * 255)), ng = min(255, int(alpha * tintG + beta * 241)), nb = min(255, int(alpha * tintB + beta * 220));
  return sw16(lgfx::color565(nr, ng, nb));
}

// RLE runs of [count][rgb565 big-endian]. The sprite buffer wants byte-swapped RGB565,
// which is big-endian byte order, so each run's two bytes go in as stored (then recoloured).
static void decodeFrame(uint16_t idx) {
  const uint8_t* p = A.data + rd32(A.offsets + 4 * idx);
  uint16_t* out = (uint16_t*)fb.getBuffer();
  int i = 0;
  uint16_t lastIn = 0xFFFF, lastOut = 0;
  while (i < DISPLAY_PIXELS) {
    int n = p[0]; uint16_t v = p[1] | (p[2] << 8); p += 3;
    if (v != lastIn) { lastIn = v; lastOut = recolor(v); }
    v = lastOut;
    if (i + n > DISPLAY_PIXELS) n = DISPLAY_PIXELS - i;
    for (int k = 0; k < n; k++) out[i + k] = v;
    i += n;
  }
}

// ---------- player ----------
// Always inside one sequence: a mood's loop, a transition, or an event. Nothing ever cuts:
// a new target waits for the current transition/event to finish, then routes there.
static int target = 0, curMood = 0, curSeq = 0, pendingEvent = -1;
static uint32_t seqStart = 0, loopSince = 0, nextFidget = 0;
static int lastFrame = -1;
static float fps = 0;

static void say(const char* fmt, ...);   // below, with the link code
static void startSeq(int s) { curSeq = s; seqStart = millis(); lastFrame = -1; }
static int nextHop(int a, int b) {
  if (A.transOf[a][b] >= 0) return A.transOf[a][b];
  if (A.base[a] != a) return A.transOf[a][A.base[a]];
  if (A.base[b] != b && A.transOf[a][A.base[b]] >= 0) return A.transOf[a][A.base[b]];
  return -1;
}
static void settle(int m) {  // arrived in mood m's loop
  curMood = m;
  if (target != m) {
    int h = nextHop(m, target);
    if (h >= 0) return startSeq(h);
    curMood = m = target;  // nothing drawn for this route: cut (shouldn't happen)
  }
  // a gag queued for a mood he never settled in (the bridge moved him on meanwhile): play the same
  // gag in the mood he did land in, rather than silently dropping it
  if (pendingEvent >= 0 && A.from[pendingEvent] != m) {
    String n = A.name[pendingEvent]; int u = n.lastIndexOf('_'), e2 = -1;
    if (u > 0) { e2 = eventIndex(n.substring(0, u) + "_" + A.moodName[m]); if (e2 < 0) e2 = eventIndex(n.substring(0, u) + "_" + A.moodName[A.base[m]]); }
    pendingEvent = e2;
  }
  if (pendingEvent >= 0 && A.from[pendingEvent] == m) {
    int e = pendingEvent; pendingEvent = -1;
    // tell the bridge the moment a gag actually starts (it may have waited for a transition), so it can play its sound in step
    if (A.name[e].startsWith("tap_")) say("gag %s", A.name[e].c_str());
    return startSeq(e);
  }
  startSeq(A.loopOf[m]); loopSince = millis();
}
static void setTarget(int m) {
  target = m;
  if (A.kind[curSeq] == LOOP) settle(curMood);
}
// returns false if there's no such event
// Tapping the glass: in the daytime every tap gets one of his gags at random, never the same one twice
// running. Every daytime mood has its own version of each (tap_<gag>_<mood>). Two taps depend on the moment:
// at night he only does the soft late-night startle (tap_startle_night), and while a meeting is coming up
// (the bridge says "p 1") or the meeting alarm is ringing he only does meeting prep (tap_prep_<mood>).
static bool prepMode = false;      // the bridge's meeting countdown is running
static const char* pickTap() {
  static const char* GAG[] = {"shock", "moto", "wolf", "accordion", "anvil", "disco", "glass", "banana", "balloon", "sneeze", "moon", "bomb"};
  static const int W[] = {2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2};
  constexpr int NG = sizeof(W) / sizeof(W[0]);
  static int last = -1;
  int total = 0; for (int i = 0; i < NG; i++) if (i != last) total += W[i];
  int x = random(total);
  for (int i = 0; i < NG; i++) { if (i == last) continue; if ((x -= W[i]) < 0) { last = i; return GAG[i]; } }
  return GAG[0];
}
static bool playEvent(String n) {
  if (n == "tap") {
    const String& m = A.moodName[target];
    n = m == "night" ? String("tap_startle") : (prepMode || m == "meeting") ? String("tap_prep") : String("tap_") + pickTap();
  }
  int e = eventIndex(n);
  if (e < 0) {  // generic names like "tap" resolve per mood: tap_idle, tap_working, ...
    e = eventIndex(n + "_" + A.moodName[target]);
    if (e < 0) e = eventIndex(n + "_" + A.moodName[A.base[target]]);
  }
  if (e < 0) return false;
  pendingEvent = e;
  if (target != A.from[e]) setTarget(A.from[e]); else if (A.kind[curSeq] == LOOP) settle(curMood);
  return true;
}

// ---------- demo: a showcase of every mood and event ----------
struct Step { char type; const char* name; uint32_t ms; };
static const Step DEMO[] = {
  {'s', "idle", 6000}, {'e', "fidget_bubble", 6500}, {'e', "fidget_twitch", 3500},
  {'s', "working", 6000}, {'e', "oops", 7000}, {'e', "tap", 5000}, {'s', "longhaul", 6500},
  {'s', "alert", 6000}, {'s', "waiting", 9000}, {'s', "done", 5000}, {'e', "tap", 4500},
  {'s', "idle", 4000}, {'e', "fidget_toss", 5500}, {'e', "hello", 7000},
  {'s', "night", 9000}, {'s', "idle", 3000},
};
static bool demo = false;
static int demoStep = -1;
static uint32_t demoNext = 0;
static void runDemo(uint32_t now) {
  if (!demo || now < demoNext) return;
  demoStep = (demoStep + 1) % (sizeof(DEMO) / sizeof(DEMO[0]));
  const Step& s = DEMO[demoStep];
  if (s.type == 's') setTarget(moodIndex(s.name)); else playEvent(s.name);
  demoNext = now + s.ms;
}

// ===================== the herd (port only; docs/PROTOCOL.md section 8) =====================
// One deer per Claude Code session, each looping its own state, drawn as transparent sprites over
// the plain background, back to front. The sprites are a "HERD" v1 section stored in the art
// partition directly after the LUMP blob, padded with 0xFF to a 4-byte boundary (layout:
// deskbuddy/art/herdbin.py). Upstream firmware never looks past the blob. No section, or a bad
// one, simply means no herd: the full-frame player is untouched. With at least minDeer slots
// filled (and not in demo) the herd is drawn instead of the full frame; the player keeps running
// underneath, so the full-frame view carries on correctly when the herd goes away.
constexpr int HERD_MAX_LAYERS = 4, HERD_MAX_SLOTS = 12, HERD_MAX_STATES = 8;   // = herdbin.py
struct Herd {
  uint8_t fps = 0, minDeer = 0, nLayers = 0, nSlots = 0, nStates = 0; uint16_t nFrames = 0, key = 0;
  uint8_t slotLayer[HERD_MAX_SLOTS]; int16_t slotX[HERD_MAX_SLOTS], slotY[HERD_MAX_SLOTS];
  uint8_t order[HERD_MAX_SLOTS];                 // slot indices in draw order: by layer, then slot
  String stateName[HERD_MAX_STATES];
  uint16_t len[HERD_MAX_LAYERS][HERD_MAX_STATES]; const uint8_t* seq[HERD_MAX_LAYERS][HERD_MAX_STATES];  // in place, in the partition
  const uint8_t* offsets = nullptr; const uint8_t* data = nullptr;
  bool ok = false;
} H;
static int8_t herdState[HERD_MAX_SLOTS];         // state index per slot, -1 = empty
static uint32_t herdStart[HERD_MAX_SLOTS];       // millis() when the slot's state last changed
static int32_t herdShown[HERD_MAX_SLOTS];        // frame drawn per slot last time (-1 empty, -2 = redraw)

// Where the LUMP blob ends: the last frame's start plus its runs up to DISPLAY_PIXELS (the port's
// baker stores frames back to back, so the largest offset is the last frame). 0 = can't tell.
static size_t lumpEnd() {
  const uint8_t* end = art + artSize;
  uint32_t last = 0;
  for (int f = 0; f < A.nFrames; f++) last = max(last, rd32(A.offsets + 4 * f));   // each < end - A.data (parseAnim)
  const uint8_t* p = A.data + last;
  for (int i = 0; i < DISPLAY_PIXELS; ) {
    if (size_t(end - p) < 3 || !p[0] || i + p[0] > DISPLAY_PIXELS) return 0;    // cut short, zero run, overshoot
    i += p[0]; p += 3;
  }
  return size_t(p - art);
}
// Same rule as parseAnim: every read bounds-checked against the partition, any doubt = no herd.
static bool parseHerd() {
  H.ok = false;
  size_t at = lumpEnd();
  if (!at || at > artSize) return false;
  size_t start = (at + 3) & ~size_t(3);
  if (start > artSize || artSize - start < 16) return false;
  for (size_t i = at; i < start; i++) if (art[i] != 0xFF) return false;
  const uint8_t* p = art + start; const uint8_t* end = art + artSize;
  auto room = [&](size_t n) { return size_t(end - p) >= n; };
  if (memcmp(p, "HERD", 4) != 0 || rd16(p + 4) != 1) return false;
  H.fps = p[6]; H.minDeer = p[7]; H.nLayers = p[8]; H.nSlots = p[9]; H.nStates = p[10];
  H.nFrames = rd16(p + 12); H.key = rd16(p + 14); p += 16;
  if (!H.fps || !H.nFrames || H.nLayers < 1 || H.nLayers > HERD_MAX_LAYERS || H.nSlots < 1 || H.nSlots > HERD_MAX_SLOTS ||
      H.nStates < 1 || H.nStates > HERD_MAX_STATES || H.minDeer < 1 || H.minDeer > H.nSlots) return false;
  if (!room(size_t(H.nLayers) * 2)) return false;
  for (int l = 0; l < H.nLayers; l++, p += 2) if (!p[0] || !p[1]) return false;       // cell w, h: draw needs only the sprite box
  if (!room(size_t(H.nSlots) * 5)) return false;
  for (int s = 0; s < H.nSlots; s++, p += 5) {
    H.slotLayer[s] = p[0]; H.slotX[s] = int16_t(rd16(p + 1)); H.slotY[s] = int16_t(rd16(p + 3));
    if (H.slotLayer[s] >= H.nLayers) return false;
  }
  for (int t = 0; t < H.nStates; t++) {
    if (!room(1) || !room(1 + size_t(p[0]))) return false;
    H.stateName[t] = rdStr(p);
    for (int u = 0; u < t; u++) if (H.stateName[u] == H.stateName[t]) return false;
  }
  for (int l = 0; l < H.nLayers; l++) for (int t = 0; t < H.nStates; t++) {
    if (!room(2)) return false;
    H.len[l][t] = rd16(p); p += 2;
    if (!H.len[l][t] || !room(size_t(H.len[l][t]) * 2)) return false;              // an empty sequence is refused
    H.seq[l][t] = p; p += size_t(H.len[l][t]) * 2;
    for (int k = 0; k < H.len[l][t]; k++) if (rd16(H.seq[l][t] + 2 * k) >= H.nFrames) return false;
  }
  if (!room(size_t(H.nFrames) * 4)) return false;
  H.offsets = p; p += size_t(H.nFrames) * 4;
  H.data = p;
  const size_t dataRoom = size_t(end - H.data);
  // walk every sprite once here, so drawing never needs a bounds check: header in the partition,
  // runs 1..255 covering exactly w*h pixels, all inside the partition
  for (int f = 0; f < H.nFrames; f++) {
    size_t off = rd32(H.offsets + 4 * f);
    if (off > dataRoom || dataRoom - off < 4) return false;
    const uint8_t* q = H.data + off;
    size_t left = dataRoom - off - 4; int wh = q[2] * q[3]; q += 4;
    for (int got = 0; got < wh; got += q[0], q += 3, left -= 3)
      if (left < 3 || !q[0] || got + q[0] > wh) return false;
  }
  int n = 0;                                     // draw order, back to front
  for (int l = 0; l < H.nLayers; l++) for (int s = 0; s < H.nSlots; s++) if (H.slotLayer[s] == l) H.order[n++] = s;
  for (int s = 0; s < HERD_MAX_SLOTS; s++) { herdState[s] = -1; herdShown[s] = -2; }
  return H.ok = true;
}
static int herdCount() { int n = 0; for (int s = 0; s < H.nSlots; s++) n += herdState[s] >= 0; return n; }
static bool herdView() { return H.ok && !demo && herdCount() >= H.minDeer; }
static bool herdAllNight() {                     // every filled slot asleep (dims the backlight like the night mood)
  if (!herdView()) return false;
  for (int s = 0; s < H.nSlots; s++) if (herdState[s] >= 0 && H.stateName[herdState[s]] != "night") return false;
  return true;
}
static void herdClear() { for (int s = 0; s < HERD_MAX_SLOTS; s++) { herdState[s] = -1; herdShown[s] = -2; } }
// "g <t0> <t1> ...": every slot at once; "-" or a missing token empties a slot. Errors change nothing.
// A slot keeping its state keeps its clock; a changed or newly filled slot starts from tick 0.
static void herdCommand(const String& arg) {
  if (!H.ok) { say("err no herd art"); return; }
  auto token = [&](int& i, String& tok) {        // next space-separated word from i; false at the end
    int len = arg.length(); while (i < len && isspace((unsigned char)arg[i])) i++;
    int j = i; while (j < len && !isspace((unsigned char)arg[j])) j++;
    tok = arg.substring(i, j); i = j; return tok.length() > 0;
  };
  int8_t want[HERD_MAX_SLOTS]; int n = 0; String tok;
  for (int s = 0; s < HERD_MAX_SLOTS; s++) want[s] = -1;
  if (arg != "off") {
    for (int i = 0; token(i, tok); ) if (++n > H.nSlots) { say("err too many deer"); return; }   // counted before names are checked
    n = 0;
    for (int i = 0; token(i, tok); n++) {
      if (tok == "-") continue;
      for (int u = 0; u < H.nStates; u++) if (H.stateName[u] == tok) want[n] = u;
      if (want[n] < 0) { say("err unknown herd state"); return; }
    }
  }
  uint32_t now = millis();
  for (int s = 0; s < H.nSlots; s++) if (want[s] != herdState[s]) { herdState[s] = want[s]; herdStart[s] = now; herdShown[s] = -2; }
  say("ok herd n=%d", herdCount());
}
// Advance every slot's clock; true if any deer's frame differs from what is on screen.
static int32_t herdFrameOf(int s, uint32_t now) {
  if (herdState[s] < 0) return -1;
  int l = H.slotLayer[s], t = herdState[s];
  uint32_t period = 1000u * H.len[l][t], age = now - herdStart[s];   // one period = fps*len ticks = a whole number of loops
  if (age >= period) { herdStart[s] += age - age % period; age %= period; }   // keeps age small: millis() wrap can't bite
  // each slot starts its loop a fraction of the way in (slot s: s/nSlots), so deer sharing a cycle are out of step
  return rd16(H.seq[l][t] + 2 * ((uint64_t(age) * H.fps / 1000 + uint32_t(s) * H.len[l][t] / H.nSlots) % H.len[l][t]));
}
static bool herdAdvance(uint32_t now) {
  bool changed = false;
  for (int s = 0; s < H.nSlots; s++) { int32_t f = herdFrameOf(s, now); if (f != herdShown[s]) { herdShown[s] = f; changed = true; } }
  return changed;
}
// One sprite straight into fb: box at (ox + x, oy + y), runs of [count][rgb565 big-endian], the key
// colour transparent, every pixel clipped to the panel. Bytes go in as stored (fb is byte-swapped
// rgb565, see decodeFrame). No body tint. parseHerd checked every sprite, so no bounds checks here.
static void herdSprite(uint16_t f, int ox, int oy, uint16_t* out) {
  const uint8_t* p = H.data + rd32(H.offsets + 4 * f);
  int x0 = ox + p[0], y0 = oy + p[1], w = p[2], h = p[3], wh = w * h; p += 4;
  if (!wh || x0 >= DISPLAY_WIDTH || y0 >= DISPLAY_HEIGHT || x0 + w <= 0 || y0 + h <= 0) return;
  int col = 0, row = 0;
  for (int got = 0; got < wh; p += 3) {
    int n = p[0]; got += n;
    if (((p[1] << 8) | p[2]) == H.key) { col += n; row += col / w; col %= w; continue; }
    uint16_t v = p[1] | (p[2] << 8);
    for (; n > 0; n--) {
      int x = x0 + col, y = y0 + row;
      if (unsigned(x) < unsigned(DISPLAY_WIDTH) && unsigned(y) < unsigned(DISPLAY_HEIGHT)) out[y * DISPLAY_WIDTH + x] = v;
      if (++col == w) { col = 0; row++; }
    }
  }
}
static void herdDraw() {                         // uses the frames herdAdvance just picked
  uint16_t* out = (uint16_t*)fb.getBuffer();
  uint16_t bg = sw16(lgfx::color565(DISPLAY_BG_R, DISPLAY_BG_G, DISPLAY_BG_B));
  for (int i = 0; i < DISPLAY_PIXELS; i++) out[i] = bg;
  for (int k = 0; k < H.nSlots; k++) { int s = H.order[k]; if (herdShown[s] >= 0) herdSprite(herdShown[s], H.slotX[s], H.slotY[s], out); }
}
// =================================== end of the herd ===================================

// ---------- things he does on his own ----------
static void autoBehaviour(uint32_t now) {
  if (demo || A.kind[curSeq] != LOOP || target != curMood) return;
  const String& m = A.moodName[curMood];
  if (m == "idle" && pendingEvent < 0) {
    if (!nextFidget) nextFidget = now + 40000 + random(50000);
    if (now > nextFidget) {
      static const char* F[] = {"fidget_toss", "fidget_twitch", "fidget_bubble"};
      nextFidget = 0; playEvent(F[random(3)]);
    }
  } else nextFidget = 0;
  if (m == "alert" && now - loopSince > ESCALATE_MS) setTarget(moodIndex("waiting"));
  if (m == "working" && now - loopSince > LONGHAUL_MS) setTarget(moodIndex("longhaul"));
}

// ---------- backlight: dims gently at night ----------
static void backlight(uint32_t now) {
  static uint32_t last = 0; static float level = BL_DAY;
  if (now - last < 20) return; last = now;
  bool night = (A.kind[curSeq] == LOOP && A.moodName[curMood] == "night") || herdAllNight();
  level += ((night ? BL_NIGHT : BL_DAY) - level) * 0.04f;
  analogWrite(PIN_BL, int(level));
}

// ---------- motion sensor (QMI8658 on I2C SDA 47 / SCL 48): tapping the glass ----------
// Sampled ~400x a second on core 0 so short taps aren't missed while core 1 is drawing.
// A tap is a sharp jolt: the acceleration jumps away from its slow-moving average.
constexpr int IMU_SDA = 47, IMU_SCL = 48;
static uint8_t imuAddr = 0;
static volatile bool tapPending = false;
static volatile float tapThreshold = 0.35f, peakJolt = 0;
static volatile uint32_t tapCount = 0;
static bool imuWrite(uint8_t reg, uint8_t v) { Wire.beginTransmission(imuAddr); Wire.write(reg); Wire.write(v); return Wire.endTransmission() == 0; }
static bool imuRead(uint8_t reg, uint8_t* buf, int n) {
  Wire.beginTransmission(imuAddr); Wire.write(reg); if (Wire.endTransmission(false) != 0) return false;
  if (Wire.requestFrom((int)imuAddr, n) != n) return false;
  for (int i = 0; i < n; i++) buf[i] = Wire.read();
  return true;
}
static bool imuInit() {
  Wire.begin(IMU_SDA, IMU_SCL, 400000);
  for (uint8_t a : {0x6B, 0x6A}) {
    imuAddr = a; uint8_t who = 0;
    if (imuRead(0x00, &who, 1) && who == 0x05) {
      imuWrite(0x60, 0xB0); delay(20);            // soft reset
      imuWrite(0x02, 0x40);                       // CTRL1: register auto-increment, little endian
      imuWrite(0x03, 0x15);                       // CTRL2: accel +-4 g, 250 Hz
      imuWrite(0x08, 0x01);                       // CTRL7: accelerometer on
      return true;
    }
  }
  imuAddr = 0; return false;
}
static void imuTask(void*) {
  float avg = 1.f; uint32_t lastTap = 0, peakAt = 0;
  for (;;) {
    uint8_t b[6];
    if (imuRead(0x35, b, 6)) {
      float x = int16_t(b[0] | b[1] << 8) / 8192.f, y = int16_t(b[2] | b[3] << 8) / 8192.f, z = int16_t(b[4] | b[5] << 8) / 8192.f;
      float mag = sqrtf(x * x + y * y + z * z), jolt = fabsf(mag - avg);
      avg += (mag - avg) * 0.02f;
      uint32_t now = millis();
      if (jolt > peakJolt || now - peakAt > 4000) { peakJolt = jolt; peakAt = now; }
      if (jolt > tapThreshold && now - lastTap > 600) { lastTap = now; tapCount++; tapPending = true; }
    }
    vTaskDelay(pdMS_TO_TICKS(2));
  }
}

// ---------- talking back: USB, and the Wi-Fi client if there is one ----------
constexpr uint16_t NET_PORT = 4210;
static String wifiSsid, netToken, tzRule;     // from flash (Preferences "lump"); password stays there
static bool wifiStarted = false, mdnsUp = false, netAuthed = false;
static WiFiServer server(NET_PORT);
static WiFiClient net;
static void say(const char* fmt, ...) {
  char b[256]; va_list ap; va_start(ap, fmt); vsnprintf(b, sizeof b, fmt, ap); va_end(ap);
  Serial.println(b);
  if (netAuthed && net.connected()) net.println(b);
}

// ---------- on his own: no bridge ----------
static uint32_t lastHost = 0, clockAt = 0;
static int32_t clockBase = -1;                 // seconds since local midnight at clockAt; -1 = unknown
static bool hostSeen = false, offline = true;  // offline until the bridge says something
static int ovWorking = 0, ovWaiting = 0, ovUnseen = 0;
static bool hostAlive(uint32_t now) { return hostSeen && now - lastHost < HOST_TIMEOUT_MS; }
static bool nightHour(int h) {                 // works whether or not the window wraps past midnight
  return NIGHT_FROM < NIGHT_UNTIL ? (h >= NIGHT_FROM && h < NIGHT_UNTIL) : (h >= NIGHT_FROM || h < NIGHT_UNTIL);
}
static bool nightNow(uint32_t now) {
  struct tm t;                                 // the internet's clock first, then the bridge's
  if (tzRule.length() && getLocalTime(&t, 0)) return nightHour(t.tm_hour);
  if (clockBase < 0) return false;
  return nightHour(((clockBase + (now - clockAt) / 1000) % 86400) / 3600);
}
static void heardFromHost() {
  bool was = offline;
  lastHost = millis(); hostSeen = true; offline = false;
  if (was) say("resync");           // the bridge resends mood, colour and corner extras
}
static void runOffline(uint32_t now) {
  if (!offline && !hostAlive(now)) {           // lost the bridge: forget what it last told us
    offline = true;
    ovWorking = ovWaiting = ovUnseen = 0; prepMode = false;
    goalR = 255; goalG = 122; goalB = 69;      // back to Tangerine (a usage or meeting colour would be stale)
    herdClear();                               // port: the herd's sessions are stale too
  }
  if (!offline || demo) return;
  int want = moodIndex(nightNow(now) ? "night" : "idle");
  if (want >= 0 && target != want && pendingEvent < 0 && A.kind[curSeq] == LOOP) setTarget(want);
}
static bool offlineMark(uint32_t now) { return offline && !demo && now > OFFLINE_MARK_AFTER_MS; }
// a little unplugged cable, gently reaching for its socket
static void drawOfflineMark(uint32_t now) {
  float t = now / 1000.f, k = 0.45f + 0.3f * sinf(t * 2.1f);
  uint16_t c = lgfx::color565(255 * k, 241 * k, 220 * k);
  int px = DISPLAY_WIDTH - 40 + int(2.5f + 2.5f * sinf(t * 1.3f));  // plug drifts 0..5 px, never reaches the socket
  fb.fillRect(DISPLAY_WIDTH - 54, DISPLAY_HEIGHT - 14, px - (DISPLAY_WIDTH - 54), 2, c);              // cable
  fb.fillRoundRect(px, DISPLAY_HEIGHT - 19, 9, 12, 2, c);             // plug
  fb.fillRect(px + 9, DISPLAY_HEIGHT - 17, 4, 2, c); fb.fillRect(px + 9, DISPLAY_HEIGHT - 11, 4, 2, c);  // prongs
  fb.fillRoundRect(DISPLAY_WIDTH - 20, DISPLAY_HEIGHT - 21, 4, 16, 1, c);            // socket
}

// ---------- corner extras ----------
// Small marks drawn over the animation so nothing is hidden when several sessions are busy:
//   bottom-left  three bouncing dots: something is working in the background
//   top-left     amber dots, one per session waiting on you (when more than he can show)
//   top-right    a twinkling sparkle: something finished that you haven't looked at yet
static uint16_t rgb(uint8_t r, uint8_t g, uint8_t b) { return lgfx::color565(r, g, b); }
static bool overlayVisible() {
  if (offlineMark(millis())) return true;
  const String& m = A.moodName[target];
  bool workingMood = m == "working" || m == "longhaul", alertMood = m == "alert" || m == "waiting";
  return (ovWorking > 0 && !workingMood) || ovWaiting >= 2 || (ovWaiting >= 1 && !alertMood) || (ovUnseen > 0 && m != "done");
}
static void drawOverlay(uint32_t now) {
  if (offlineMark(now)) drawOfflineMark(now);
  const String& m = A.moodName[target];
  bool workingMood = m == "working" || m == "longhaul", alertMood = m == "alert" || m == "waiting";
  float t = now / 1000.f;
  if (ovWorking > 0 && !workingMood) {
    for (int i = 0; i < 3; i++) {
      float b = max(0.f, sinf(t * 6 - i * 0.9f));
      fb.fillCircle(16 + i * 10, DISPLAY_HEIGHT - 14 - b * 4, 2.5f, rgb(255 * (0.45f + 0.55f * b), 241 * (0.45f + 0.55f * b), 220 * (0.45f + 0.55f * b)));
    }
  }
  if (ovWaiting >= 2 || (ovWaiting >= 1 && !alertMood)) {
    float pulse = 0.6f + 0.4f * sinf(t * 5);
    for (int i = 0; i < min(ovWaiting, 5); i++) fb.fillCircle(14 + i * 11, 14, 3.5f, rgb(255 * pulse, 181 * pulse, 71 * pulse));
  }
  if (ovUnseen > 0 && m != "done") {
    for (int k = 0; k < min(ovUnseen, 2); k++) {
      float s = (k ? 4.f : 6.f) * (0.75f + 0.25f * sinf(t * 4 + k * 2));
      int x = DISPLAY_WIDTH - 16 - k * 13, y = 16 + k * 6;
      uint16_t c = rgb(200, 255, 210);
      fb.fillTriangle(x, y - s, x + s * 0.3f, y, x - s * 0.3f, y, c); fb.fillTriangle(x, y + s, x + s * 0.3f, y, x - s * 0.3f, y, c);
      fb.fillTriangle(x - s, y, x, y - s * 0.3f, x, y + s * 0.3f, c); fb.fillTriangle(x + s, y, x, y - s * 0.3f, x, y + s * 0.3f, c);
    }
  }
}

// ---------- serial ----------
static void reply() {
  say("ok mode=%s target=%s playing=%s(%s) fps=%.1f frames=%u seqs=%u",
    demo ? "demo" : offline ? "offline" : "direct", A.moodName[target].c_str(), A.name[curSeq].c_str(),
    A.kind[curSeq] == LOOP ? "loop" : A.kind[curSeq] == TRANS ? "transition" : "event", fps, A.nFrames, A.nSeqs);
}
static void setWifi(String a);
static void wifiReport();
static void handleLine(String ln, bool fromNet = false) {
  ln.trim(); if (!ln.length()) return;
  if (fromNet && !netAuthed) {                 // a network client must pair first
    if (netToken.length() >= 8 && ln == "k " + netToken) { netAuthed = true; net.println("ok paired"); heardFromHost(); }
    else { net.println("err pairing"); net.stop(); }
    return;
  }
  char cmd = ln[0];
  if (cmd == 'w') { if (fromNet) say("err w is USB only"); else setWifi(ln.substring(1)); return; }
  if (cmd == 'W') return wifiReport();
  String arg = ln.substring(1); arg.trim(); arg.toLowerCase();
  heardFromHost();
  if (cmd == 'h') { long s = arg.toInt(); if (s >= 0 && s < 86400) { clockBase = s; clockAt = millis(); } return; }
  if (cmd == 's') {
    if (arg == "demo" || arg == "cycle") { demo = true; demoNext = 0; return reply(); }
    int m = moodIndex(arg);
    if (m < 0) { say("err unknown mood"); return; }
    // repeating the current mood is a no-op, so the bridge can re-assert its mood without
    // restarting the loop or undoing an escalation (alert -> waiting) the board made itself
    // (night is chosen by the bridge, so "s idle" while at night does wake him)
    bool selfEscalated = A.moodName[target] == "waiting" || A.moodName[target] == "longhaul";
    bool same = !demo && (m == target || (selfEscalated && A.base[target] == m));
    demo = false;
    if (!same) setTarget(m);
    return reply();
  }
  if (cmd == 'e') {
    demo = false;
    if (!playEvent(arg)) { say("err unknown event"); return; }
    return reply();
  }
  if (cmd == 'o') {
    int w = 0, a = 0, u = 0;
    sscanf(arg.c_str(), "%d %d %d", &w, &a, &u);
    ovWorking = max(0, w); ovWaiting = max(0, a); ovUnseen = max(0, u); lastFrame = -1;
    say("ok overlay working=%d waiting=%d unseen=%d", ovWorking, ovWaiting, ovUnseen);
    return;
  }
  if (cmd == 'i') { say("ok imu=%s peak=%.2fg taps=%lu threshold=%.2fg", imuAddr ? "on" : "missing", (float)peakJolt, (unsigned long)tapCount, (float)tapThreshold); return; }
  if (cmd == 'T') { float t = arg.toFloat(); if (t > 0.05f && t < 4) tapThreshold = t; say("ok threshold=%.2fg", (float)tapThreshold); return; }
  if (cmd == 'c') {
    if (arg.startsWith("#")) arg = arg.substring(1);
    if (arg.length() != 6) { say("err bad colour"); return; }
    long c = strtol(arg.c_str(), nullptr, 16);
    goalR = (c >> 16) & 255; goalG = (c >> 8) & 255; goalB = c & 255;
    say("ok colour %06lX", c);
    return;
  }
  if (cmd == 'X') { tapPending = true; return; }     // pretend the glass was tapped (for testing)
  if (cmd == 'p') { prepMode = arg.toInt() != 0; say("ok prep=%d", prepMode ? 1 : 0); return; }   // meeting countdown running?
  if (cmd == '?') return reply();
  if (cmd == 'g') return herdCommand(arg);       // port: the herd (PROTOCOL section 8)
  say("err unknown command");
}
static void pollSerial() {
  static String buf;
  while (Serial.available()) { char ch = Serial.read(); if (ch == '\n' || ch == '\r') { if (buf.length()) handleLine(buf); buf = ""; } else if (buf.length() < 240) buf += ch; }
}

// ---------- Wi-Fi ----------
static void webBegin();                         // below, with the update server
static void wifiBegin() {
  Preferences pr; pr.begin("lump", true);
  wifiSsid = pr.getString("ssid", ""); String pass = pr.getString("pass", "");
  netToken = pr.getString("token", ""); tzRule = pr.getString("tz", "");
  pr.end();
  if (!wifiSsid.length()) { WiFi.mode(WIFI_OFF); Serial.println("wifi not set up"); return; }
  WiFi.mode(WIFI_STA); WiFi.setHostname("lump"); WiFi.setAutoReconnect(true);
  WiFi.begin(wifiSsid.c_str(), pass.c_str());
  if (tzRule.length()) configTzTime(tzRule.c_str(), "pool.ntp.org", "time.apple.com");
  server.begin(); server.setNoDelay(true);
  webBegin();
  wifiStarted = true;
  Serial.printf("wifi joining %s\n", wifiSsid.c_str());
}
// "w <ssid>\t<password>\t<token>\t<tz>" saves and restarts; "w" alone forgets
static void setWifi(String a) {
  if (a.startsWith(" ")) a = a.substring(1);
  Preferences pr; pr.begin("lump", false);
  if (!a.length()) { pr.clear(); pr.end(); say("ok wifi forgotten, restarting"); Serial.flush(); delay(300); ESP.restart(); }
  String f[4]; int n = 0, from = 0;
  for (int i = 0; i <= (int)a.length() && n < 4; i++)
    if (i == (int)a.length() || a[i] == '\t') { f[n++] = a.substring(from, i); from = i + 1; }
  if (n < 3 || !f[0].length() || f[2].length() < 8) { pr.end(); say("err use: w <ssid> TAB <password> TAB <token> [TAB <tz>]"); return; }
  pr.putString("ssid", f[0]); pr.putString("pass", f[1]); pr.putString("token", f[2]);
  if (n >= 4 && f[3].length()) pr.putString("tz", f[3]);
  pr.end();
  say("ok wifi saved ssid=%s, restarting", f[0].c_str()); Serial.flush(); delay(300); ESP.restart();
}
static void wifiReport() {
  if (!wifiStarted) return say("ok wifi=off");
  struct tm t; bool ntp = tzRule.length() && getLocalTime(&t, 0);
  bool up = WiFi.status() == WL_CONNECTED;
  say("ok wifi=%s ssid=%s ip=%s rssi=%d clock=%s client=%s", up ? "connected" : "joining", wifiSsid.c_str(),
      up ? WiFi.localIP().toString().c_str() : "-", up ? WiFi.RSSI() : 0,
      ntp ? "internet" : clockBase >= 0 ? "bridge" : "none", netAuthed && net.connected() ? "paired" : "none");
}
static void pollNet() {
  if (!wifiStarted) return;
  static uint32_t lastCheck = 0; static String buf;
  uint32_t now = millis();
  if (now - lastCheck > 1000) {                // announce lump.local whenever we're on the network
    lastCheck = now;
    bool up = WiFi.status() == WL_CONNECTED;
    if (up && !mdnsUp) { mdnsUp = MDNS.begin("lump"); if (mdnsUp) { MDNS.addService("deskbuddy", "tcp", NET_PORT); Serial.printf("wifi up %s\n", WiFi.localIP().toString().c_str()); } }
    else if (!up && mdnsUp) { MDNS.end(); mdnsUp = false; }
  }
  WiFiClient c = server.accept();
  if (c) { if (net) net.stop(); net = c; net.setNoDelay(true); netAuthed = false; buf = ""; }  // newest wins
  if (!net) return;
  if (!net.connected()) { net.stop(); netAuthed = false; return; }
  while (net.available()) {
    char ch = net.read();
    if (ch == '\n' || ch == '\r') { if (buf.length()) handleLine(buf, true); buf = ""; if (!net) return; }
    else if (buf.length() < 240) buf += ch;
  }
}

// ---------- updates over Wi-Fi ----------
static WebServer web(80);
static uint32_t restartAt = 0;
static bool webAuthed() { return netToken.length() >= 8 && web.header("X-Lump-Token") == netToken; }
static String hex(const uint8_t* b, int n) { static const char* H = "0123456789abcdef"; String s; for (int i = 0; i < n; i++) { s += H[b[i] >> 4]; s += H[b[i] & 15]; } return s; }
// SHA-256 of the first len bytes of a partition (len 0 = nothing to compare: empty string)
static String partSha(const esp_partition_t* part, size_t len) {
  if (!part || !len || len > part->size) return "";
  mbedtls_sha256_context c; mbedtls_sha256_init(&c); mbedtls_sha256_starts(&c, 0);
  static uint8_t buf[4096];
  for (size_t off = 0; off < len; off += sizeof buf) {
    size_t n = min(sizeof buf, len - off);
    if (esp_partition_read(part, off, buf, n) != ESP_OK) { mbedtls_sha256_free(&c); return ""; }
    mbedtls_sha256_update(&c, buf, n);
  }
  uint8_t out[32]; mbedtls_sha256_finish(&c, out); mbedtls_sha256_free(&c);
  return hex(out, 32);
}
// shown on the glass while an update streams in (drawn straight to the screen: he isn't animating)
static void progress(const char* what, size_t done, size_t total) {
  static uint32_t last = 0;
  if (done && done != total && millis() - last < 150) return;
  last = millis();
  uint16_t cream = lgfx::color565(255, 241, 220);
  if (!done) { tft.fillScreen(TFT_BLACK); tft.setTextColor(cream); tft.setTextDatum(middle_center); tft.drawString(what, DISPLAY_WIDTH / 2, DISPLAY_HEIGHT / 2 - 20); tft.drawRect(DISPLAY_WIDTH / 8, DISPLAY_HEIGHT / 2 + 5, DISPLAY_WIDTH * 3 / 4, 14, cream); }
  if (total) tft.fillRect(DISPLAY_WIDTH / 8 + 2, DISPLAY_HEIGHT / 2 + 7, int(float(DISPLAY_WIDTH * 3 / 4 - 4) * min(done, total) / total), 10, cream);
}
static void onInfo() {
  if (!webAuthed()) return web.send(401, "text/plain", "pairing token needed\n");
  const esp_partition_t* running = esp_ota_get_running_partition();
  String j = "{\"running\":\"" + String(running ? running->label : "?") + "\"";
  j += ",\"app_sha\":\"" + partSha(running, web.arg("app_len").toInt()) + "\"";
  j += ",\"art_sha\":\"" + partSha(artPart, web.arg("art_len").toInt()) + "\"";
  j += ",\"art_ok\":" + String(A.ok ? "true" : "false");
  j += ",\"art_room\":" + String(artPart ? artPart->size : 0);
  const esp_partition_t* next = esp_ota_get_next_update_partition(nullptr);
  j += ",\"app_room\":" + String(next ? next->size : 0) + "}\n";
  web.send(200, "application/json", j);
}
// shared by both uploads: the streaming state of the one in progress
static bool upOk = false; static String upErr; static size_t upSize = 0, upErased = 0;
static mbedtls_sha256_context upSha;
static void upFail(const String& e) { if (upOk) { upOk = false; upErr = e; Serial.printf("update failed: %s\n", e.c_str()); } }
static void onAppData() {
  HTTPRaw& r = web.raw();
  if (r.status == RAW_START) {
    upOk = webAuthed(); upErr = upOk ? "" : "pairing token needed";
    if (!upOk) return;
    upSize = web.header("X-Lump-Size").toInt();
    A.ok = false; progress("updating program", 0, upSize);
    if (!Update.begin(upSize ? upSize : UPDATE_SIZE_UNKNOWN)) return upFail(String("begin: ") + Update.errorString());
    if (web.header("X-Lump-MD5").length() == 32) Update.setMD5(web.header("X-Lump-MD5").c_str());
  } else if (r.status == RAW_WRITE && upOk) {
    if (Update.write(r.buf, r.currentSize) != r.currentSize) return upFail(String("write: ") + Update.errorString());
    progress("updating program", r.totalSize, upSize);
  } else if (r.status == RAW_END && upOk) {
    if (!Update.end(true)) return upFail(String("check: ") + Update.errorString());
  } else if (r.status == RAW_ABORTED) { upFail("upload cut short"); Update.abort(); }
}
static void onArtData() {
  HTTPRaw& r = web.raw();
  if (r.status == RAW_START) {
    upOk = webAuthed(); upErr = upOk ? "" : "pairing token needed";
    if (!upOk) return;
    upSize = web.header("X-Lump-Size").toInt(); upErased = 0;
    if (!artPart || !upSize || upSize > artPart->size) return upFail("art missing size or too big for the partition");
    A.ok = false; progress("updating drawings", 0, upSize);
    mbedtls_sha256_init(&upSha); mbedtls_sha256_starts(&upSha, 0);
  } else if (r.status == RAW_WRITE && upOk) {
    size_t at = r.totalSize - r.currentSize;
    if (at + r.currentSize > upSize) return upFail("more data than X-Lump-Size");
    while (upErased < at + r.currentSize) {        // erase 64 KB blocks just ahead of the data
      size_t n = min<size_t>(0x10000, artPart->size - upErased);
      if (esp_partition_erase_range(artPart, upErased, n) != ESP_OK) return upFail("erase failed");
      upErased += n;
    }
    if (esp_partition_write(artPart, at, r.buf, r.currentSize) != ESP_OK) return upFail("write failed");
    mbedtls_sha256_update(&upSha, r.buf, r.currentSize);
    progress("updating drawings", r.totalSize, upSize);
  } else if (r.status == RAW_END && upOk) {
    uint8_t out[32]; mbedtls_sha256_finish(&upSha, out);
    if (r.totalSize != upSize) return upFail("size mismatch");
    String want = web.header("X-Lump-Sha256"); want.toLowerCase();
    if (want.length() && want != hex(out, 32)) return upFail("sha256 mismatch");
  } else if (r.status == RAW_ABORTED) upFail("upload cut short");
}
static void onUpdateDone() {
  if (upOk) { web.send(200, "text/plain", "ok, restarting\n"); Serial.println("update ok, restarting"); restartAt = millis() + 500; }
  else {
    web.send(upErr == "pairing token needed" ? 401 : 500, "text/plain", "err " + upErr + "\n");
    if (upErr != "pairing token needed") restartAt = millis() + 500;   // the screen was taken over: start clean
  }
}
static void webBegin() {
  static const char* keep[] = {"X-Lump-Token", "X-Lump-Size", "X-Lump-MD5", "X-Lump-Sha256"};
  web.collectHeaders(keep, 4);
  web.on("/info", HTTP_GET, onInfo);
  web.on("/update/app", HTTP_POST, onUpdateDone, onAppData);
  web.on("/update/art", HTTP_POST, onUpdateDone, onArtData);
  web.begin();
}

void setup() {
  Serial.begin(115200);
  pinMode(PIN_BL, OUTPUT); analogWrite(PIN_BL, BL_DAY);
  tft.init(); tft.setRotation(PRISM_ROTATION); tft.fillScreen(TFT_BLACK);
  fb.setColorDepth(16); fb.setPsram(false);
  if (!fb.createSprite(DISPLAY_WIDTH, DISPLAY_HEIGHT)) { fb.setPsram(true); fb.createSprite(DISPLAY_WIDTH, DISPLAY_HEIGHT); }
  if (!mapArt() || !parseAnim()) {
    A.ok = false;
    Serial.println("err lump art missing or bad (send it: tools/ota.py --art)");
    tft.setTextColor(lgfx::color565(255, 241, 220)); tft.setTextDatum(middle_center);
    tft.drawString("no drawings yet", DISPLAY_WIDTH / 2, DISPLAY_HEIGHT / 2 - 16); tft.drawString("tools/ota.py --art", DISPLAY_WIDTH / 2, DISPLAY_HEIGHT / 2 + 4);
    wifiBegin();                                   // still reachable, so the art can be sent
    return;
  }
  Serial.printf("desk-buddy lump ready: %u moods, %u sequences, %u frames\n", A.nMoods, A.nSeqs, A.nFrames);
  if (parseHerd()) Serial.printf("herd ready: %u layers, %u slots, %u states, %u frames\n", H.nLayers, H.nSlots, H.nStates, H.nFrames);
  randomSeed(esp_random());
  if (imuInit()) { xTaskCreatePinnedToCore(imuTask, "imu", 4096, nullptr, 2, nullptr, 0); Serial.println("imu ready"); }
  else Serial.println("imu not found");
  curMood = target = 0; startSeq(A.loopOf[0]); loopSince = millis();
  wifiBegin();
}

void loop() {
  pollSerial();
  pollNet();
  if (wifiStarted) web.handleClient();
  if (restartAt && millis() > restartAt) ESP.restart();
  if (!A.ok) { delay(20); return; }
  if (tapPending) {
    tapPending = false;
    say("tap");                                    // the bridge decides what a tap means for Claude
    playEvent("tap");                              // he reacts in every mood (the bridge may then move him on)
  }
  uint32_t now = millis();                         // read after the tap: a gag started this pass must not look old
  runDemo(now);
  runOffline(now);
  autoBehaviour(now);
  backlight(now);

  int32_t age = int32_t(now - seqStart);         // signed: something started after 'now' is age 0, not 49 days
  uint32_t tick = age > 0 ? uint32_t(age) * A.fps / 1000 : 0;
  if (A.kind[curSeq] != LOOP && tick >= A.len[curSeq]) { settle(A.to[curSeq]); tick = 0; }
  uint32_t pos = A.kind[curSeq] == LOOP ? tick % A.len[curSeq] : min<uint32_t>(tick, A.len[curSeq] - 1);
  uint16_t idx = rd16(A.seq[curSeq] + 2 * pos);
  // fade the body colour toward its goal (~1 s), redrawing as it changes
  static uint32_t lastFade = 0;
  if (now - lastFade >= 30 && (fabsf(goalR - tintR) + fabsf(goalG - tintG) + fabsf(goalB - tintB)) > 1.5f) {
    lastFade = now;
    tintR += (goalR - tintR) * 0.12f; tintG += (goalG - tintG) * 0.12f; tintB += (goalB - tintB) * 0.12f;
    lastFrame = -1;
  }
  static uint32_t lastOverlayTick = 0;
  uint32_t overlayTick = now / 100;              // corner extras animate at ~10 fps
  bool ov = overlayVisible();
  bool herd = herdView();                          // port: the herd replaces the full frame (the player runs on underneath)
  bool ovTicked = ov && overlayTick != lastOverlayTick;
  if (herd ? (herdAdvance(now) || ovTicked) : (idx != lastFrame || ovTicked)) {
    lastOverlayTick = overlayTick;
    if (herd) herdDraw(); else { decodeFrame(idx); for (int s = 0; s < HERD_MAX_SLOTS; s++) herdShown[s] = -2; }
    if (ov) drawOverlay(now);
    fb.pushSprite(0, 0);
    lastFrame = herd ? -1 : idx;                   // after the herd, the full frame is drawn afresh
    static uint32_t t0 = now; static int n = 0;
    if (++n, now - t0 >= 2000) { fps = n * 1000.f / (now - t0); n = 0; t0 = now; }
  }
  delay(2);
}
