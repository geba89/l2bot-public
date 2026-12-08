/* Route 3, milestones 2-3: run our code inside L2.exe, then draw into its D3D9 frame.
 *
 * INJECTION (milestone 2)
 * L2.exe imports dsetup.dll, so the loader maps it at process start before any game code
 * runs. dsetup.dll is the legacy DirectX *installer* library -- 18 exports, none of which a
 * running game calls -- which makes it the cheapest proxy target in the client. Crucially it
 * is NOT d3d9.dll, so this does not collide with a future d3d9 performance wrapper.
 *
 * Every export is forwarded to dsetup_orig.dll by the PE loader itself (see the /export
 * directives below), so there is no thunk code and no calling-convention risk: the forwarder
 * is a string in the export table, resolved at load time.
 *
 * OVERLAY (milestone 3)
 * L2.exe imports Direct3DCreate9 directly, so we IAT-hook that one import and wrap what comes
 * back: Direct3DCreate9 -> IDirect3D9::CreateDevice -> IDirect3DDevice9::EndScene. Chaining
 * through the objects avoids scanning memory for the device or hardcoding any address.
 *
 * Vtable hooking (rather than inline patching) is deliberate: it needs no disassembler, and
 * the client has neither ASLR nor DEP, so nothing fights us.
 *
 * The test quad drawn in EndScene is milestone 3's exit criterion -- proof we can composite
 * into the client's frame. CEF's rendered page replaces it in milestone 4.
 */
#define CINTERFACE          /* d3d9 as C vtables: dev->lpVtbl->Method(dev, ...) */
#define COBJMACROS
/* winsock2.h MUST precede windows.h. windows.h drags in the Winsock 1.1 header, and including
 * 2.x afterwards redefines sockaddr, fd_set, timeval and friends -- a wall of errors that
 * points at the Windows SDK rather than at the include order that caused it. */
#include <winsock2.h>
#include <windows.h>
#include <windowsx.h>
#include <stdarg.h>
#include <stddef.h>                 /* offsetof, for the v49 notify locator */
#include <string.h>
#include <tlhelp32.h>
#include <d3d9.h>

#include "shareframe.h"
/* The cipher and the AuthLogin parse live in their own header so they can be tested without a
 * game client -- see test-sessionkeys.c, which builds the packet from the Java definitions. */
#include "sessionkeys.h"

#pragma comment(lib, "user32.lib")
/* getsockname/ntohs for the pairing hook. ws2_32 is already loaded in the process by the time
 * we use it -- this only satisfies the linker. */
#pragma comment(lib, "ws2_32.lib")

/* Forwarded to ddraw_orig.dll (the renamed stock ddraw). */
#pragma comment(linker, "/export:AcquireDDThreadLock=ddraw_orig.AcquireDDThreadLock")
#pragma comment(linker, "/export:CompleteCreateSysmemSurface=ddraw_orig.CompleteCreateSysmemSurface")
#pragma comment(linker, "/export:D3DParseUnknownCommand=ddraw_orig.D3DParseUnknownCommand")
#pragma comment(linker, "/export:DDGetAttachedSurfaceLcl=ddraw_orig.DDGetAttachedSurfaceLcl")
#pragma comment(linker, "/export:DDInternalLock=ddraw_orig.DDInternalLock")
#pragma comment(linker, "/export:DDInternalUnlock=ddraw_orig.DDInternalUnlock")
#pragma comment(linker, "/export:DSoundHelp=ddraw_orig.DSoundHelp")
#pragma comment(linker, "/export:DirectDrawCreate=ddraw_orig.DirectDrawCreate")
#pragma comment(linker, "/export:DirectDrawCreateClipper=ddraw_orig.DirectDrawCreateClipper")
#pragma comment(linker, "/export:DirectDrawCreateEx=ddraw_orig.DirectDrawCreateEx")
#pragma comment(linker, "/export:DirectDrawEnumerateA=ddraw_orig.DirectDrawEnumerateA")
#pragma comment(linker, "/export:DirectDrawEnumerateExA=ddraw_orig.DirectDrawEnumerateExA")
#pragma comment(linker, "/export:DirectDrawEnumerateExW=ddraw_orig.DirectDrawEnumerateExW")
#pragma comment(linker, "/export:DirectDrawEnumerateW=ddraw_orig.DirectDrawEnumerateW")
#pragma comment(linker, "/export:DllCanUnloadNow=ddraw_orig.DllCanUnloadNow")
#pragma comment(linker, "/export:DllGetClassObject=ddraw_orig.DllGetClassObject")
#pragma comment(linker, "/export:GetDDSurfaceLocal=ddraw_orig.GetDDSurfaceLocal")
#pragma comment(linker, "/export:GetOLEThunkData=ddraw_orig.GetOLEThunkData")
#pragma comment(linker, "/export:GetSurfaceFromDC=ddraw_orig.GetSurfaceFromDC")
#pragma comment(linker, "/export:RegisterSpecialCase=ddraw_orig.RegisterSpecialCase")
#pragma comment(linker, "/export:ReleaseDDThreadLock=ddraw_orig.ReleaseDDThreadLock")
#pragma comment(linker, "/export:SetAppCompatData=ddraw_orig.SetAppCompatData")

/* Vtable slots, per the method order in d3d9.h. */
#define VT_D3D9_CREATEDEVICE 16
#define VT_DEVICE_RESET      16
#define VT_DEVICE_PRESENT    17
/* IUnknown's three, then Present. */
#define VT_SWAPCHAIN_PRESENT 3
#define VT_DEVICE_ENDSCENE   42

/* Size of the browser surface. Fixed for now; milestone 5 makes it resizable. */
#define CEF_W 800
#define CEF_H 600

static HMODULE g_self;
static IDirect3DDevice9 *g_device;
static int g_logged_draw;
static int g_logged_frame;
static int g_host_started;
static HANDLE g_map;
static struct l2chill_frame_header *g_frame;
static IDirect3DTexture9 *g_texture;
static IDirect3DDevice9 *g_texture_dev;   /* the device g_texture belongs to */
static unsigned int g_last_seq;
/* The last frame_id the texture holds IN FULL, and whether it holds one at all. Together they
 * decide whether the next paint can be applied as a patch -- see upload_frame. */
static unsigned int g_last_frame_id;
static int g_tex_primed;
static HWND g_hwnd;
static WNDPROC g_wndproc;
static int g_focus;
/* Scratch for the WndProc's key path -- one resolution of a press, used by both the cast
 * branch and the publish branch below it. Not state: it is dead the moment the case ends. */
static int g_act_down;
/* Whether the BROWSER believes the cursor is on the page. Deliberately separate from
 * g_mouse_inside, which means "the panel owns the mouse" and drives the input masking: over a
 * display-only region the page is told where the cursor is (so it can hover) while the game
 * keeps the mouse (so the click still lands there). One flag could not say both. */
static int g_mouse_on_page;
/* Whether the game's chat line is open and possibly holding the player's half-typed text. See
 * the note in WM_KEYDOWN; it decides whether a synthesised command has to clear it first. */
static int g_chat_open;
static int g_hotkey_logged;
/* Bounded at 40 in the WM_KEYDOWN hook. There to find which key opens the client's own Options
 * dialog, which no config on disk records -- see the note there. */
static int g_keylog_seen;
static int g_claim_logged;
static int g_enter_logged;
static int g_keyfwd_logged;                  /* first few keys handed to the page */
static int g_tex_fail_logged;                /* say it once, not once per frame */
/* Set while inside a __try that EXPECTS to fault, so the crash logger can tell our own handled
 * faults from a real one. Declared here with the other flags because the guarded readers are
 * far above the handler that reads it. */
static volatile long g_in_guarded_read;
static int g_overlay_off;                    /* l2chill.off with no words -- idle the thread */
static int g_off_verify, g_off_walk, g_off_draw;   /* per-subsystem, from the file's contents */
static int g_texture_w, g_texture_h;         /* what the texture was ACTUALLY allocated for */
static int StrStrIA_local(const char *haystack, const char *needle);
static volatile int g_mode_change_seen;      /* a display-mode message has arrived */
static volatile DWORD g_mode_change_at;      /* when, so the stand-down can expire */
static int g_walk_logged;                    /* breadcrumbs, capped */
static int g_modemsg_logged;
static int g_last_cx, g_last_cy;             /* so a restore is not mistaken for a resize */

static void install_crash_logger(void);
static void read_overlay_switch(void);

/* DOES THE PANEL OWN THE KEYBOARD RIGHT NOW?
 *
 * Two conditions, and both are needed. g_focus says the player last clicked ON the panel, which
 * is the manual way back out -- clicking the world always returns the keyboard even if the page
 * never asks. kbd_want says the page actually has something to type into: a text field, or the
 * keybind editor waiting for a press.
 *
 * The click alone used to decide it, and that made the game go deaf after any click on the
 * panel. Worse for the feature that exposed it: a key bound in the editor was then swallowed by
 * the page every time it was pressed, instead of firing the slot it had just been given.
 */
static int keyboard_is_ours(void)
{
    return g_focus && g_frame && g_frame->kbd_want;
}
static DWORD g_kbs_last;
static DWORD g_typed_at;        /* when a printable character last arrived */
/* When the server last put a window on screen that has a field in it -- a shop, or an NPC
 * dialog. Not a guess about what the player is doing: the server SAID so. */
static DWORD g_modal_at;
/* After we synthesise a command, watch what the client ACTUALLY sends.
 *
 * This exists because the last version of this code logged "the half-typed chat line was
 * discarded first" while the opposite was happening: it recorded the keys we PRESSED, which
 * only ever proved that we tried. The outbound stream is already decrypted for the cipher
 * work, and it settles the question outright --
 *
 *     0x2f RequestMagicSkillUse   the command ran; this is what /useskill turns into
 *     0x38 Say2                   it went to CHAT instead, which is the failure
 *
 * A deadline rather than a packet count, because ValidatePosition alone fills the gap. */
static unsigned int g_synth_watch_until;
static const char *g_synth_what = "";
static int g_mouse_inside;
/* Keys we produced ourselves are in flight until this tick.
 *
 * A DEADLINE rather than a flag, and that distinction is the bug it fixes. SendInput queues
 * events for the OS to deliver; the game reads them on its own schedule, frames later. A flag
 * set around the SendInput calls and cleared immediately afterwards is already false by the
 * time the game looks, so every mask below reasserted itself and swallowed exactly the keys we
 * had just produced -- the client typed, and the game never heard it.
 *
 * Generous on purpose: an extra half second of the panel not masking input is unnoticeable,
 * and being too brief is silent failure. */
static DWORD g_synth_until;

/* Open the window for a synthesis of a KNOWN SIZE.
 *
 * A flat 800ms was right when a command was about twenty keystrokes and wrong the moment
 * clearing the chat line pushed it past a hundred: SendInput only queues, the game reads a few
 * per frame, and when the deadline expires mid-sequence the masks come back live and eat
 * whatever is left. The visible result is a command that half-arrives -- the backspaces land,
 * the text does not, the player's message survives, and the NEXT attempt presses Return on a
 * line it believes is empty and sends it.
 *
 * That is exactly the failure the note above predicted, reached by making the sequence longer
 * without making its budget longer. So the budget is now derived from the sequence.
 *
 * 25ms a key is deliberately loose. Being generous costs a moment of the panel not masking its
 * own input, which nobody can perceive; being tight costs a command, silently. */
static void begin_synthesis(int keys)
{
    DWORD ms = 600u + 25u * (DWORD)(keys < 0 ? 0 : keys);
    if (ms > 4000u)
        ms = 4000u;
    g_synth_until = GetTickCount() + ms;
}

static int synthesising(void)
{
    return g_synth_until != 0 && (int)(GetTickCount() - g_synth_until) < 0;
}
static UINT g_logged_chains = 0xFFFFFFFFu;   /* swap chain count, logged on change */
static int  g_logged_same_rt = -2;           /* whether the RT is swap chain 0's back buffer */
static unsigned int g_present_count;         /* frames seen by our Present hook */
static unsigned int g_upload_count;          /* browser frames copied into the texture */
static int g_di_logged;                      /* first few DirectInput reads, for diagnosis */
static int g_poll_logged;                    /* first few user32 button polls, ditto */
static int g_click_logged;                   /* first few clicks, ditto */
static unsigned int g_d3d_count;             /* IDirect3D9 objects the client has created */
static unsigned int g_device_count;          /* devices created through a hooked object */
static unsigned int g_sc_present_count;      /* frames seen by the swap chain Present hook */
static unsigned int g_endscene_count;        /* scenes ended on the device we know about */
static unsigned int g_present_at_last_sc;    /* to tell the two present paths apart */
static LONG g_watcher_started;
/* The vtable slots we patched, remembered so the watcher can check they are STILL ours.
 * Addresses into d3d9.dll's image, not into any object -- safe to read after the device that
 * gave them to us has been released, as long as d3d9.dll is still loaded. */
static void **g_present_slot;
static void **g_sc_present_slot;
static void **g_endscene_slot;

typedef IDirect3D9 *(WINAPI *PFN_Direct3DCreate9)(UINT);
typedef HRESULT (STDMETHODCALLTYPE *PFN_CreateDevice)(IDirect3D9 *, UINT, D3DDEVTYPE, HWND,
                                                      DWORD, D3DPRESENT_PARAMETERS *,
                                                      IDirect3DDevice9 **);
typedef HRESULT (STDMETHODCALLTYPE *PFN_Present)(IDirect3DDevice9 *, const RECT *, const RECT *,
                                                 HWND, const RGNDATA *);
typedef HRESULT (STDMETHODCALLTYPE *PFN_Reset)(IDirect3DDevice9 *, D3DPRESENT_PARAMETERS *);
typedef HRESULT (STDMETHODCALLTYPE *PFN_SCPresent)(IDirect3DSwapChain9 *, const RECT *,
                                                   const RECT *, HWND, const RGNDATA *, DWORD);
typedef HRESULT (STDMETHODCALLTYPE *PFN_EndScene)(IDirect3DDevice9 *);
typedef SHORT (WINAPI *PFN_GetKeyState)(int);
typedef SHORT (WINAPI *PFN_GetAsyncKeyState)(int);
typedef BOOL (WINAPI *PFN_GetKeyboardState)(PBYTE);

/* Defined further down, next to the other transition logging, but called from upload_frame
 * which appears before it. */
static void note_page_state(const char *reason);

static PFN_Direct3DCreate9 real_Direct3DCreate9;
static PFN_CreateDevice    real_CreateDevice;
static PFN_Present         real_Present;
static PFN_Reset           real_Reset;
static PFN_SCPresent       real_sc_present;
static PFN_EndScene        real_EndScene;
static PFN_GetKeyState        real_GetKeyState;
static PFN_GetAsyncKeyState   real_GetAsyncKeyState;
static PFN_GetKeyboardState   real_GetKeyboardState;

/* ---------------------------------------------------------------- logging */

static void log_line(const char *fmt, ...)
{
    char path[MAX_PATH], line[1024];
    DWORD n, written;
    SYSTEMTIME st;
    HANDLE h;
    va_list ap;
    char *slash;

    n = GetModuleFileNameA(g_self, path, MAX_PATH);
    if (n == 0 || n >= MAX_PATH)
        return;
    slash = strrchr(path, '\\');
    if (!slash)
        return;
    lstrcpyA(slash + 1, "l2chill_proxy.log");

    GetLocalTime(&st);
    n = (DWORD)wsprintfA(line, "%04d-%02d-%02d %02d:%02d:%02d  pid=%lu  ",
                         st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute, st.wSecond,
                         GetCurrentProcessId());
    va_start(ap, fmt);
    n += (DWORD)wvsprintfA(line + n, fmt, ap);
    va_end(ap);
    n += (DWORD)wsprintfA(line + n, "\r\n");

    h = CreateFileA(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                    NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE)
        return;
    /* ROLL OVER at 32 MB: the log grew without bound (284 MB by 2026-09-28) and every line reopens
     * the file. The previous one is kept as l2chill_proxy.log.1 (replaced at the next roll). */
    if (GetFileSize(h, NULL) > 32u * 1024u * 1024u) {
        char old[MAX_PATH];
        CloseHandle(h);
        lstrcpynA(old, path, MAX_PATH - 3);
        lstrcatA(old, ".1");
        MoveFileExA(path, old, MOVEFILE_REPLACE_EXISTING);
        h = CreateFileA(path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE,
                        NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
        if (h == INVALID_HANDLE_VALUE)
            return;
    }
    SetFilePointer(h, 0, NULL, FILE_END);
    WriteFile(h, line, n, &written, NULL);
    CloseHandle(h);
}

/* ------------------------------------------------------------ vtable hook */

static void *hook_vtable(void *obj, int slot, void *replacement)
{
    void **vtbl = *(void ***)obj;
    void *original;
    DWORD old;

    if (!VirtualProtect(&vtbl[slot], sizeof(void *), PAGE_READWRITE, &old))
        return NULL;
    original = vtbl[slot];
    vtbl[slot] = replacement;
    VirtualProtect(&vtbl[slot], sizeof(void *), old, &old);
    return original;
}

/* Address of a vtable slot, for later verification. The vtable belongs to the class, not the
 * object, so this stays valid after the object is gone. */
static void **vtable_slot(void *obj, int slot)
{
    return &(*(void ***)obj)[slot];
}

static int write_slot(void **slot, void *value)
{
    DWORD old;

    if (!VirtualProtect(slot, sizeof(void *), PAGE_READWRITE, &old))
        return 0;
    *slot = value;
    VirtualProtect(slot, sizeof(void *), old, &old);
    return 1;
}

/* Hook `slot` unless it is already ours, storing the original the FIRST time only.
 *
 * A D3D9 vtable lives in d3d9.dll and is shared by every object of that class in the process,
 * so patching the second device's Present patches the same memory as the first. Storing the
 * "original" unconditionally would therefore set real_Present to my_Present the moment a
 * second device appeared, and the first frame after that would recurse until the stack ran
 * out. Which is a much worse bug than the one being chased.
 *
 * Re-hooking is still attempted rather than skipped, because a vtable can genuinely come back
 * unpatched: unloading and reloading d3d9.dll restores it from the file image.
 *
 * Returns 1 if this call installed the hook, 0 if it was already in place. */
static int hook_vtable_once(void *obj, int slot, void *replacement, void **original)
{
    void *previous = hook_vtable(obj, slot, replacement);

    if (!previous || previous == replacement)
        return 0;
    *original = previous;
    return 1;
}

/* --------------------------------------------------- game session (pairing) */

/* Follow the game connection, so the panel can pair itself with no player input.
 *
 * Engine.dll imports connect(), recv() and send() from ws2_32.dll BY NAME, which makes all
 * three an IAT patch exactly like Direct3DCreate9 -- no reverse engineering, no scanning, no
 * dependence on anything internal to the client. Verified against the shipped binaries:
 *
 *     Engine.dll   ws2_32.dll   connect, socket, getsockname, send, recv, ...
 *
 * connect() only registers the socket now; what proves identity is read off the handshake
 * itself, further down. Everything here fails silently: if a hook does not land, no session is
 * published and the panel falls back to the manual code.
 */
typedef int (WSAAPI *PFN_connect)(SOCKET, const struct sockaddr *, int);
static PFN_connect real_connect;

static void watch_socket(SOCKET s);   /* defined with the session-key capture, below */
static void forget_world(const char *why);   /* defined with the radar, below */
static int StrStrIA_local(const char *haystack, const char *needle);   /* defined with logging */

/* Remember the socket so recv/send can follow this connection's handshake.
 *
 * This used to also read the local port with getsockname() and publish it for pairing. That
 * design is dead: NAT rewrites the source port between here and the server -- measured, the
 * client's socket said 59833 for a connection the game server saw as 28417 -- so the two ends
 * could never compare the same number. The session keys replaced it, and the port code is gone
 * rather than left inert, because a plausible-looking value that cannot work is worse than no
 * value at all.
 *
 * What survives from it is the lesson written into the error handling below, which cost a
 * crash to learn and applies to every hook in this file. */
static int WSAAPI my_connect(SOCKET s, const struct sockaddr *name, int namelen)
{
    const int rc = real_connect(s, name, namelen);

    /* Preserve the Winsock error code across everything we do.
     *
     * A non-blocking connect() returns SOCKET_ERROR with WSAEWOULDBLOCK, and the caller reads
     * the error to learn the connection is merely IN PROGRESS. A single call of ours that
     * succeeded reset the last error to 0, so the client saw "connect failed, error 0", took a
     * path it never expects to take, and died with a general protection fault in
     * CAuthSocket::OnUserNetmessage.
     *
     * A hook must be invisible. Anything it calls has to leave no trace in caller-visible
     * state -- and on Windows the last-error value is caller-visible state. */
    const int saved_error = WSAGetLastError();

    watch_socket(s);

    WSASetLastError(saved_error);
    return rc;
}

/* ------------------------------------------- session keys (auto-pairing) */

/* Read the login session keys off the game connection, so the panel can prove which account
 * it belongs to with no player input at all.
 *
 * This replaces the source-port design, which NAT kills: measured here, the client's own
 * socket reported 59833 for a connection the game server saw as 28417. No amount of care on
 * either side can correlate two different numbers.
 *
 * The keys work where the port could not because they are not derived from the connection.
 * The login server minted them, the client presents them to prove it just authenticated, and
 * the game server keeps them on L2GameClient. Per-login, so two characters from one machine
 * are still distinguishable; address-independent, so NAT cannot touch them.
 *
 * NOTHING HERE READS A PASSWORD. Credentials go to the LOGIN server (2106) on a different
 * connection that is not hooked. This reads the GAME connection's AuthLogin, which carries an
 * account name and four post-authentication tokens the server already holds.
 *
 * Every byte parsed below is defined by Java in this repo -- framing in mmocore/SelectorThread,
 * the packet in serverpackets/KeyPacket, the cipher in network/GameCrypt, the fields in
 * clientpackets/AuthLogin. Nothing is inferred from observation, so where this disagrees with
 * those files, those files are right. See instructions-from-macos-autopair-5.txt.
 */

/* Enough for the handshake. KeyPacket is 25 bytes on the wire and AuthLogin is well under 100;
 * the cap exists to bound a stream that turns out not to be the protocol we expect. */
#define L2_STREAM_CAP   512
#define L2_WATCH_MAX    4

/* Inbound needs far more room than the handshake did. Most packets are small; the cap is what
 * we are willing to HOLD, not what we can survive -- anything larger is skipped byte-for-byte
 * with the cipher advanced by its size, so the stream stays in step even when we decline to
 * read a packet. */
#define L2_IN_CAP 16384

/* Outbound packets are small -- movement, actions, a line of chat. This is what we are willing
 * to hold; anything larger is skipped with the counter advanced by its size, so the key stays
 * in step even when we decline to read the body. */
#define L2_OB_CAP 8192

struct sock_watch {
    SOCKET s;
    int in_use;
    int have_key;
    int done;                  /* outbound: AuthLogin captured, or not this stream */
    int in_dead;               /* inbound framing lost; separate, because the outbound half
                                * finishes on purpose and must not stop the live stream */
    unsigned char key[16];     /* the initial key, as read from KeyPacket */

    /* Live cipher state, one per direction, exactly as GameCrypt keeps _inKey and _outKey.
     * Ours are named from the CLIENT's point of view: in_key decrypts what the server sent. */
    unsigned char in_key[16];
    int live;                  /* KeyPacket seen; everything after it is encrypted */

    unsigned char in_buf[L2_IN_CAP];
    int in_len;
    int skip;                  /* inbound bytes still to discard from an oversized packet */
    unsigned char out_buf[L2_STREAM_CAP];
    int out_len;

    /* THE OUTBOUND CIPHER, tracked the same way as the inbound one.
     *
     * The handshake reader above decrypts exactly one packet -- AuthLogin, with the key still
     * in its initial state -- and stops. This carries the counter forward over every packet the
     * client sends, which is what a bridge needs before it can put a packet of its own onto the
     * wire: to encrypt one correctly you must know the key the server expects NEXT, and that is
     * a running total of every body size sent so far.
     *
     * Right now it only WATCHES, and the histogram below is how we know it is right. */
    unsigned char ob_key[16];
    int ob_live;
    int ob_dead;
    unsigned char ob_buf[L2_OB_CAP];
    int ob_len;
    int ob_skip;
    unsigned int ob_seen[256];
    unsigned int ob_packets;
    unsigned int ob_verified;   /* packets our re-encryption reproduced exactly */
    unsigned int ob_mismatch;   /* and any it did not, which would be fatal to own the stream */

    /* THE BRIDGE. Two keys where the client has one: cli_key reads what the client produced,
     * srv_key writes what the server will read. They are identical until the first injection
     * and diverge by exactly its size afterwards, which is the whole trick -- the client never
     * learns that anything was inserted, because we re-encrypt everything it sends. */
    unsigned char srv_key[16];
    int tx_live;                /* the bridge is carrying this socket */
    int tx_dead;                /* fell back to passing bytes through untouched */
    int tx_committed;           /* something has been injected; falling back is no longer safe */
    unsigned char tx_in[L2_OB_CAP];
    int tx_in_len;
    unsigned char tx_out[L2_OB_CAP * 2];
    int tx_out_len;

    /* Checkpoint evidence. A stream in sync repeats a small set of opcodes; one that has lost
     * the counter looks uniformly random. That difference is visible in a histogram and is the
     * only cheap way to prove the cipher state is right without decoding every packet. */
    unsigned int seen[256];
    unsigned int packets;
    int logged;
};

static struct sock_watch g_watch[L2_WATCH_MAX];
static unsigned int g_session_seq;

static void bridge_reset(const char *why);
static void republish_if_pending(void);
static void bridge_lock(void);            /* defined with the bridge further down; used by every */
static void bridge_unlock(void);          /* packet builder, which all sit above it */
static int g_inject_len;                  /* (tentative definition; the queue itself is below) */
static int g_republish_pending;           /* the section was mapped: the network thread republishes */

static void watch_socket(SOCKET s)
{
    int i, slot = -1;

    for (i = 0; i < L2_WATCH_MAX; i++) {
        if (g_watch[i].s == s) { slot = i; break; }        /* handle reused after close */
        if (slot < 0 && !g_watch[i].in_use) slot = i;
    }
    if (slot < 0)
        slot = 0;                                          /* oldest wins; this is a handshake */
    ZeroMemory(&g_watch[slot], sizeof(g_watch[slot]));
    g_watch[slot].s = s;
    g_watch[slot].in_use = 1;
    bridge_reset("a new connection");     /* nothing of ours goes out on a stale (maybe reused) handle */
    forget_world("a new connection");     /* a reconnect is a new session: the old world is gone */
}

static struct sock_watch *find_watch(SOCKET s)
{
    int i;

    for (i = 0; i < L2_WATCH_MAX; i++)
        if (g_watch[i].in_use && g_watch[i].s == s)
            return &g_watch[i];
    return NULL;
}

/* Parse a decrypted AuthLogin and publish it for the panel. The parsing itself is in
 * sessionkeys.h and is covered by desk tests; this is only the publishing half. */
static int capture_session(const unsigned char *body, int len)
{
    struct l2_session_keys keys;

    if (!g_frame || !l2_parse_authlogin(body, len, &keys))
        return 0;

    g_frame->play_key1  = keys.play_key1;
    g_frame->play_key2  = keys.play_key2;
    g_frame->login_key1 = keys.login_key1;
    g_frame->login_key2 = keys.login_key2;
    lstrcpynA(g_frame->account, keys.account, sizeof(g_frame->account));

    /* Published last, so the host can never read a half-written session. */
    MemoryBarrier();
    g_frame->session_seq = ++g_session_seq;

    /* The account name is logged; THE KEYS ARE NOT. They are live credentials for this
     * session, and a log file that gets pasted into a chat window is the wrong place for
     * them. The account name is enough to tell whether the parse worked. */
    log_line("session keys captured for account '%s' -- auto-pairing can prove itself",
             keys.account);
    return 1;
}

/* ------------------------------------------------------------------ vitals
 *
 * The first thing read out of the live stream, and the model for everything after it.
 *
 * Two packets, both defined in this repository rather than observed:
 *
 *   UserInfo (0x04)      serverpackets/UserInfo.java -- the whole character, sent on entering
 *                        the world. Its prefix is fixed: X, Y, Z, heading, objectId, name,
 *                        race, sex, class, level, exp, six stats, then max/cur HP and MP. The
 *                        class field is written by one branch or the other but is always
 *                        exactly one D, so the offsets after it do not move.
 *
 *   StatusUpdate (0x0e)  serverpackets/StatusUpdate.java -- objectId, a count, then that many
 *                        (id, value) pairs. Sent for EVERY object, so it is only ours when the
 *                        object id matches the one UserInfo gave us. Without that check the
 *                        panel would cheerfully show a monster's HP as the player's.
 */
#define L2_SU_LEVEL   0x01
#define L2_SU_EXP     0x02
#define L2_SU_CUR_HP  0x09
#define L2_SU_MAX_HP  0x0a
#define L2_SU_CUR_MP  0x0b
#define L2_SU_MAX_MP  0x0c
#define L2_SU_CUR_CP  0x21
#define L2_SU_MAX_CP  0x22

static struct {
    int have;
    unsigned int obj_id;
    char name[32];
    int level;
    int cur_hp, max_hp;
    int cur_mp, max_mp;
    int cur_cp, max_cp;
    int class_id;
    int race_id;
    unsigned int exp_lo, exp_hi;
    /* The character sheet. Same packet, fixed offsets -- see shareframe.h. */
    int str_, dex_, con_, int_, wit_, men_;
    int sp, cur_load, max_load;
    int p_atk, p_def, m_atk, m_def, accuracy, evasion, critical;
    int atk_spd, cast_spd, speed;
    int karma, pk_kills, pvp_kills, recom_have, recom_left;
    /* WHERE WE ARE. UserInfo has always carried it at offsets 1, 5 and 9 -- the parser skipped
     * straight past to the object id at 17 -- and without it "the nearest monster" and "the item
     * at my feet" cannot be computed at all. Refreshed by the movement packets too, because a
     * position taken once at login is wrong the moment the player walks. */
    int x, y, z;
    int heading;                 /* 0..65535 as the client counts it; see parse_user_info */
    unsigned int logged_at;      /* GetTickCount of the last line, to keep the log readable */
} g_vitals;

/* THE DYES. HennaInfo (0xe4) states the six bonuses outright as bytes, which is why the sheet's
 * old "not derivable here" was wrong: UserInfo carries the FINAL attribute with the dye already
 * folded in, and the base lives in the server's class templates -- so the delta cannot be worked
 * out from UserInfo alone, and does not have to be.
 *
 * Kept in its own struct rather than folded into g_vitals because it arrives in its own packet
 * on its own schedule: EnterWorld sends one at login, and another follows every henna change. */
static struct {
    int str, dex, con, int_, wit, men;
    int count;
} g_dye;

static unsigned int rd32(const unsigned char *p)
{
    return (unsigned int)p[0] | ((unsigned int)p[1] << 8) |
           ((unsigned int)p[2] << 16) | ((unsigned int)p[3] << 24);
}

/* A writeH. Only PartySpelled needs one so far -- every other list this file reads is D-shaped --
 * but reading two bytes with rd32 and masking would take four, and the two extra land inside the
 * NEXT field of a packed record. */
static unsigned int rd16(const unsigned char *p)
{
    return (unsigned int)p[0] | ((unsigned int)p[1] << 8);
}

/* Publish to the panel, and log at a much slower rate than we publish.
 *
 * The seqlock is what makes a torn read impossible rather than unlikely: the counter goes odd
 * before the fields change and even after, so a reader that sees an odd value, or a different
 * value either side of its read, knows to try again. Cheaper than a mutex and it cannot block
 * the game's network thread, which is where this runs. */
static void publish_vitals(const char *why)
{
    const unsigned int now = GetTickCount();

    if (g_frame) {
        g_frame->vitals_seq++;              /* odd: a write is in progress */
        MemoryBarrier();
        g_frame->level  = g_vitals.level;
        g_frame->cur_hp = g_vitals.cur_hp;
        g_frame->max_hp = g_vitals.max_hp;
        g_frame->cur_mp = g_vitals.cur_mp;
        g_frame->max_mp = g_vitals.max_mp;
        g_frame->cur_cp = g_vitals.cur_cp;
        g_frame->max_cp = g_vitals.max_cp;
        g_frame->class_id = g_vitals.class_id;
        g_frame->race_id = g_vitals.race_id;
        g_frame->str_ = g_vitals.str_;   g_frame->dex_ = g_vitals.dex_;
        g_frame->con_ = g_vitals.con_;   g_frame->int_ = g_vitals.int_;
        g_frame->wit_ = g_vitals.wit_;   g_frame->men_ = g_vitals.men_;
        g_frame->sp = g_vitals.sp;
        g_frame->cur_load = g_vitals.cur_load;  g_frame->max_load = g_vitals.max_load;
        g_frame->p_atk = g_vitals.p_atk;   g_frame->p_def = g_vitals.p_def;
        g_frame->m_atk = g_vitals.m_atk;   g_frame->m_def = g_vitals.m_def;
        g_frame->accuracy = g_vitals.accuracy;  g_frame->evasion = g_vitals.evasion;
        g_frame->critical = g_vitals.critical;
        g_frame->atk_spd = g_vitals.atk_spd;    g_frame->cast_spd = g_vitals.cast_spd;
        g_frame->speed = g_vitals.speed;
        g_frame->karma = g_vitals.karma;
        g_frame->pk_kills = g_vitals.pk_kills;  g_frame->pvp_kills = g_vitals.pvp_kills;
        g_frame->recom_have = g_vitals.recom_have;
        g_frame->recom_left = g_vitals.recom_left;
        /* From HennaInfo, not UserInfo, so these are published beside the sheet rather than
         * parsed with it -- they arrive in their own packet at login and again on every change. */
        g_frame->dye_str   = g_dye.str;
        g_frame->dye_dex   = g_dye.dex;
        g_frame->dye_con   = g_dye.con;
        g_frame->dye_int   = g_dye.int_;
        g_frame->dye_wit   = g_dye.wit;
        g_frame->dye_men   = g_dye.men;
        g_frame->dye_count = g_dye.count;
        g_frame->exp_lo = g_vitals.exp_lo;
        g_frame->exp_hi = g_vitals.exp_hi;
        lstrcpynA(g_frame->char_name, g_vitals.name, sizeof(g_frame->char_name));
        MemoryBarrier();
        g_frame->vitals_seq++;              /* even: consistent again */
    }

    /* Once every five seconds in the log. The panel gets every change; the file is only there
     * to prove the numbers are real, and it did that already. */
    if (g_vitals.logged_at && (now - g_vitals.logged_at) < 5000u)
        return;
    g_vitals.logged_at = now;
    log_line("vitals (%s): %s lvl %d  HP %d/%d  MP %d/%d  CP %d/%d", why, g_vitals.name,
             g_vitals.level, g_vitals.cur_hp, g_vitals.max_hp,
             g_vitals.cur_mp, g_vitals.max_mp, g_vitals.cur_cp, g_vitals.max_cp);
}

/* The character is no longer in the world, so stop describing them.
 *
 * Without this the HUD kept the last character's health on the login screen, which is worse
 * than showing nothing: numbers that are wrong look exactly like numbers that are right.
 *
 * Two packets mean it, and both are cheap to recognise:
 *   0x5f  RestartResponse    -- "Restart" back to character selection, same connection
 *   0x13  CharSelectionInfo  -- the character list, which is where that lands
 *
 * Logging out entirely closes the socket instead, and watch_socket() clears the slot when the
 * handle is reused, so the next login starts from nothing either way. */
static void forget_target(void);         /* defined with the rest of the target, below */
/* The inventory's own count, cleared when the character leaves the world. Declared here because
 * forget_character runs well above where the inventory reader lives. */
static unsigned int g_item_count;
/* Defined with the target parsers below, but the character sheet needs it first: UserInfo's
 * title is the one variable-length field standing between the fixed block and the PK counts. */
static int rd_utf16(const unsigned char *b, int len, int at, char *out, int cap);

static void clear_character_state(void);

static void forget_character(const char *why)
{
    bridge_reset(why);                    /* out of the world: the next session's first send re-arms it */
    /* The target goes with the character unconditionally -- before the early return, because a
     * target can outlive vitals we already cleared, and a target frame floating on the character
     * selection screen is the same class of lie as a stale health bar. */
    forget_target();
    if (!g_vitals.have)
        return;
    log_line("character gone (%s); clearing the HUD", why);
    ZeroMemory(&g_vitals, sizeof(g_vitals));
    if (g_frame) {
        g_frame->vitals_seq++;
        MemoryBarrier();
        g_frame->char_name[0] = '\0';
        g_frame->level = 0;
        g_frame->cur_hp = g_frame->max_hp = 0;
        g_frame->cur_mp = g_frame->max_mp = 0;
        g_frame->cur_cp = g_frame->max_cp = 0;
        g_frame->buffs_seq++;
        MemoryBarrier();
        g_frame->buff_count = 0;
        MemoryBarrier();
        g_frame->buffs_seq++;
        g_frame->items_seq++;
        MemoryBarrier();
        g_frame->item_count = 0;
        MemoryBarrier();
        g_frame->items_seq++;
        g_item_count = 0;
        g_frame->skills_seq++;
        MemoryBarrier();
        g_frame->skill_count = 0;
        MemoryBarrier();
        g_frame->skills_seq++;
        g_frame->class_id = -1;
        g_frame->race_id = -1;
        g_frame->exp_lo = g_frame->exp_hi = 0;
        MemoryBarrier();
        g_frame->vitals_seq++;

        /* EVERYTHING ELSE THE CHARACTER OWNED, and it is everything.
         *
         * This used to clear the vitals, buffs, items and skills, which was the whole HUD when it
         * was written. It is not any more: pressing Restart left the party roster, the clan, the
         * pet, the quest journal, the macros, the dyes and the chat log of the PREVIOUS character
         * on screen, and the next one to log in inherited them. A clan window belonging to
         * somebody who is no longer here is the same class of lie as a stale health bar, which is
         * the reason the original clearing existed.
         *
         * The two ASK blocks go too. An invitation is addressed to a character; carrying it across
         * a restart offers the next one a party they were never asked to join, and answering it
         * sends a packet about somebody who has left the world. */
        g_frame->party_seq++;
        MemoryBarrier();
        g_frame->party_count = 0;
        g_frame->party_leader_obj = 0;
        MemoryBarrier();
        g_frame->party_seq++;

        g_frame->clan_seq++;
        MemoryBarrier();
        g_frame->clan_id = 0;
        g_frame->clan_member_count = 0;
        g_frame->clan_skill_count = 0;
        g_frame->clan_war_count = 0;
        g_frame->clan_name[0] = '\0';
        MemoryBarrier();
        g_frame->clan_seq++;

        g_frame->clan_detail_seq++;
        MemoryBarrier();
        g_frame->clan_detail_name[0] = '\0';
        g_frame->clan_detail_privs = -1;
        MemoryBarrier();
        g_frame->clan_detail_seq++;

        g_frame->pet_seq++;
        MemoryBarrier();
        g_frame->pet_obj = 0;
        g_frame->pet_effect_count = 0;
        MemoryBarrier();
        g_frame->pet_seq++;

        g_frame->quest_seq++;
        MemoryBarrier();
        g_frame->quest_count = 0;
        MemoryBarrier();
        g_frame->quest_seq++;

        g_frame->macro_seq++;
        MemoryBarrier();
        g_frame->macro_count = 0;
        g_frame->macro_total = 0;
        MemoryBarrier();
        g_frame->macro_seq++;

        g_frame->ask_seq++;
        MemoryBarrier();
        g_frame->ask_kind = L2CHILL_ASK_NONE;
        g_frame->ask_name[0] = '\0';
        MemoryBarrier();
        g_frame->ask_seq++;

        g_frame->crest_seq++;
        MemoryBarrier();
        g_frame->crest_id = 0;
        g_frame->crest_len = 0;
        MemoryBarrier();
        g_frame->crest_seq++;

        g_frame->dye_str = g_frame->dye_dex = g_frame->dye_con = 0;
        g_frame->dye_int = g_frame->dye_wit = g_frame->dye_men = 0;
        g_frame->dye_count = 0;
    }

    /* The DLL's own copies go too, and that lives further down the file where those globals are
     * declared. Splitting it costs one forward declaration and keeps every piece of state next to
     * the parser that fills it. */
    clear_character_state();
}

static void parse_user_info(const unsigned char *b, int len)
{
    int i, n = 0, name_end = -1, at;

    if (len < 24)
        return;
    /* 1 opcode + X,Y,Z,heading (16) -> objectId at 17, name from 21. */
    g_vitals.obj_id = rd32(b + 17);
    g_vitals.x = (int)rd32(b + 1);
    g_vitals.y = (int)rd32(b + 5);
    g_vitals.z = (int)rd32(b + 9);
    /* WHICH WAY WE ARE FACING, at 13, sitting between z and the object id and stepped over ever
     * since this parser was written. Nothing needed it until the radar, which cannot say "that
     * one is behind you" without it. */
    g_vitals.heading = (int)rd32(b + 13);

    for (i = 21; i + 1 < len; i += 2) {
        if (b[i] == 0x00 && b[i + 1] == 0x00) { name_end = i; break; }
    }
    if (name_end < 0)
        return;
    for (i = 21; i + 1 <= name_end - 1 && n < (int)sizeof(g_vitals.name) - 1; i += 2) {
        if (b[i + 1] != 0x00 || b[i] < 0x20 || b[i] > 0x7E)
            return;                       /* not a name; publish nothing rather than a guess */
        g_vitals.name[n++] = (char)b[i];
    }
    g_vitals.name[n] = '\0';

    /* race, sex, class, level, exp(8), STR..MEN(24), maxHp, curHp, maxMp, curMp */
    {
        const unsigned int race = rd32(b + name_end + 2);
        g_vitals.race_id = (race <= 4u) ? (int)race : -1;   /* Race.java: human..dwarf */
    }
    at = name_end + 2 + 4 + 4 + 4;
    if (at + 4 + 8 + 24 + 16 > len)
        return;
    g_vitals.level = (int)rd32(b + at);
    g_vitals.exp_lo = rd32(b + at + 4);        /* writeQ, little-endian: low word first */
    g_vitals.exp_hi = rd32(b + at + 8);
    at += 4 + 8 + 24;
    g_vitals.max_hp = (int)rd32(b + at);
    g_vitals.cur_hp = (int)rd32(b + at + 4);
    g_vitals.max_mp = (int)rd32(b + at + 8);
    g_vitals.cur_mp = (int)rd32(b + at + 12);

    /* THE CHARACTER SHEET, from this same packet and nothing else.
     *
     * Everything from here to the title sits at a FIXED offset, and the reason is worth knowing
     * before anyone tries to "improve" it: the dress-me branch and the plain branch write the
     * same NUMBER of paperdoll fields, so which one ran does not move anything after them.
     *
     *   +16..+24   sp, current load, max load
     *   +236       P.Atk, and then eleven more -- past 136 bytes of paperdoll ids and 68 of
     *              augmentation shorts
     *   +284       run speed, the first of the eight speeds
     *   +364       the title, where the fixed part ends
     *
     * Each of those is pinned in test-packets.c against a packet built from UserInfo.java, and
     * that is the only reason to trust a number this specific. The six base stats need no
     * arithmetic at all -- they are the 24 bytes immediately before maxHp. */
    if (at + 288 <= len) {
        g_vitals.str_ = (int)rd32(b + at - 24);
        g_vitals.dex_ = (int)rd32(b + at - 20);
        g_vitals.con_ = (int)rd32(b + at - 16);
        g_vitals.int_ = (int)rd32(b + at - 12);
        g_vitals.wit_ = (int)rd32(b + at - 8);
        g_vitals.men_ = (int)rd32(b + at - 4);

        g_vitals.sp       = (int)rd32(b + at + 16);
        g_vitals.cur_load = (int)rd32(b + at + 20);
        g_vitals.max_load = (int)rd32(b + at + 24);

        g_vitals.p_atk    = (int)rd32(b + at + 236);
        g_vitals.atk_spd  = (int)rd32(b + at + 240);
        g_vitals.p_def    = (int)rd32(b + at + 244);
        g_vitals.evasion  = (int)rd32(b + at + 248);
        g_vitals.accuracy = (int)rd32(b + at + 252);
        g_vitals.critical = (int)rd32(b + at + 256);
        g_vitals.m_atk    = (int)rd32(b + at + 260);
        g_vitals.cast_spd = (int)rd32(b + at + 264);   /* mAtkSpd is the client's cast speed */
        g_vitals.m_def    = (int)rd32(b + at + 272);
        g_vitals.karma    = (int)rd32(b + at + 280);
        g_vitals.speed    = (int)rd32(b + at + 284);

        /* PK and PvP counts are the only two behind the title, so they are the only two that
         * need a string walked to reach them. A title that does not terminate leaves the two
         * counts alone rather than reading whatever followed as a number. */
        {
            char title[64];
            const int after = rd_utf16(b, len, at + 364, title, sizeof(title));
            if (after > 0 && after + 27 <= len) {
                /* clan id, crest, ally id, ally crest (16), relation (4), then three flag
                 * bytes -- mount type, private store, dwarven craft. */
                g_vitals.pk_kills  = (int)rd32(b + after + 23);
                g_vitals.pvp_kills = (int)rd32(b + after + 27);
            }
        }
    }

    g_vitals.class_id = -1;

    /* CP, counted BACKWARDS from the end of the packet.
     *
     * Forwards is not reachable. Between cur_mp and CP the packet carries the title and the
     * cubic list, both variable length, so a forward walk would have to parse forty fields to
     * arrive at two -- and be wrong from then on the first time the server writes one of them
     * differently.
     *
     * Backwards there is nothing variable at all. Everything after cur_cp is writeC and writeD:
     *
     *   enchant 1, team 1, clanCrestLarge 4, noble 1, hero 1, fishing 1, fish xyz 12,
     *   nameColor 4, running 1, pledgeClass 4, pledgeType 4, titleColor 4, cursedLevel 4  = 42
     *
     * so cur_cp is at len-46 and max_cp at len-50. The four bytes before them are UserInfo's
     * literal writeD(0x00) -- "special effects", never anything else -- which is the anchor:
     * if the arithmetic is off by even one field, that word is not zero and we publish nothing
     * rather than a number that looks plausible. That check is the whole reason to trust this. */
    if (len >= 58 && rd32(b + len - 54) == 0u) {
        const int mcp = (int)rd32(b + len - 50);
        const int ccp = (int)rd32(b + len - 46);
        /* CP is bounded by max HP in this chronicle, so an implausible pair means the anchor
         * matched by luck. Zero max CP is legitimate -- most classes have none until level 40 --
         * and the panel already knows to hide the row rather than draw an empty bar. */
        if (mcp >= 0 && ccp >= 0 && ccp <= mcp && mcp <= 1000000) {
            const unsigned int cls = rd32(b + len - 58);
            g_vitals.max_cp = mcp;
            g_vitals.cur_cp = ccp;
            /* The class id rides on the SAME anchor. It is the field immediately before the
             * zero word, so if CP is trustworthy this is too -- and it is what puts a class
             * name under the character's name instead of nothing. 139 covers every Interlude
             * class with room to spare; anything above it means the anchor lied. */
            g_vitals.class_id = (cls <= 139u) ? (int)cls : -1;
            /* Recommends ride the same anchor, two fields further back: inventory limit sits at
             * len-60, the mount npc id at len-64, and the two recommend counts before that. */
            g_vitals.recom_have = (int)(b[len - 66] | (b[len - 65] << 8));
            g_vitals.recom_left = (int)(b[len - 68] | (b[len - 67] << 8));
        } else {
            log_line("UserInfo CP rejected: %d/%d in %d bytes", ccp, mcp, len);
        }
    }

    g_vitals.have = 1;
    publish_vitals("UserInfo");
}

/* ------------------------------------------------------------------ target
 *
 * Three packets again, and this time none of them is enough on its own:
 *
 *   MyTargetSelected (0xa6)  objectId, then a "colour" which is our level MINUS theirs. The
 *                            client is never told a monster's absolute level; it is told the
 *                            difference, because that is what colours the name. We know our own
 *                            level, so the absolute value falls out -- and needs no name table.
 *   TargetUnselected (0x2a)  the target is gone. Sent on deselect and on death.
 *   NpcInfo (0x16)           the name and whether it is attackable.
 *   StatusUpdate (0x0e)      the HP, addressed to the target's object id. The server sends one
 *                            immediately after a select, so the bar is right before the fight.
 *
 * The awkward one is NpcInfo, and the reason is ORDER: it is sent when a monster comes into
 * VIEW, which is almost always well before it is targeted. Reading it only while something is
 * targeted would therefore find the name for nothing but a monster that walked up after being
 * selected. So every NpcInfo goes into a small cache and the target select reads it back.
 *
 * Direct-mapped, no eviction policy, no allocation: a collision loses one name and the frame
 * shows a level and an HP bar instead, which is the same thing that happens for a monster the
 * server never named. Losing a name is not worth a hash table on the network thread. */
/* 128 was not enough and the failure was silent in the worst way: a miss produced an empty
 * name AND hostile = 0, so a perfectly ordinary monster came up nameless with a FRIENDLY green
 * bar. Object ids are handed out sequentially, so `obj % N` spreads them well -- the problem
 * was purely capacity, with a few hundred objects in view against 128 slots. 2048 slots is
 * 80 KB and makes a collision rare rather than routine. */
#define L2_NPC_CACHE 2048

static struct npc_seen {
    unsigned int obj;                  /* 0 = empty slot */
    unsigned int npc_id;               /* template id, the 1000000 bias removed */
    int hostile;
    int x, y, z;                       /* NpcInfo offsets 13, 17, 21; kept fresh by movement */
    int dead;                          /* Die (0x06) said so, or NpcInfo's isAlikeDead did */
    char name[32];
} g_npc_cache[L2_NPC_CACHE];

/* ITEMS LYING ON THE GROUND.
 *
 * The panel could not offer Pick Up because it did not know an object id to pick UP -- we parse
 * the character's bag and never parsed the world. That was a gap in what we read, not something
 * the protocol withholds: SpawnItem and DropItem both carry the object id and the position, and
 * GetItem and DeleteObject say when one is gone.
 *
 * Small and fixed. A field of loot is a few dozen items, and the oldest is the one worth losing
 * if that is ever wrong -- picking up the nearest is a question about what is at your feet now.
 */
#define L2_GROUND_CACHE 96
#define L2_GROUND_FORGET 4000.0          /* a cached drop this far from us is forgotten: we teleported or
                                          * walked away, no DeleteObject comes for it, and it cannot be
                                          * picked up from here (the server re-announces it if we return) */
static struct ground_item {
    unsigned int obj;                  /* 0 = empty slot */
    unsigned int item_id;
    int x, y, z;
} g_ground[L2_GROUND_CACHE];

/* Squared distance of a cached drop from us, in doubles (a 20000-unit difference squared and
 * summed overflows an int). */
static double ground_d2(unsigned int i)
{
    double dx = (double)g_ground[i].x - g_vitals.x, dy = (double)g_ground[i].y - g_vitals.y;
    return dx * dx + dy * dy;
}


/* OTHER PLAYERS, from CharInfo (0x03).
 *
 * Needed because half the action bar is about people: invite to party, change leader, oust,
 * challenge to a duel, add a friend. Every one of those packets identifies its subject by NAME
 * -- readS -- and this server offers no object-id alternative for any of them.
 *
 * That is not as awkward as it sounds, because it is also how the game plays: you TARGET
 * someone and press invite. So the name we need is the name of whoever is targeted, and CharInfo
 * carries it in the same shape UserInfo does -- x, y, z at 1, 5, 9 and the object id at 17 with
 * the name at 21. The client is told this for everyone it can see; we were discarding it. */
#define L2_PLAYER_CACHE 64
static struct player_seen {
    unsigned int obj;                  /* 0 = empty slot */
    int x, y, z;
    char name[32];
} g_players[L2_PLAYER_CACHE];

static struct {
    unsigned int obj;                  /* 0 = nothing targeted */
    unsigned int npc_id;
    int level;
    int cur_hp, max_hp;
    int hostile;
    char name[32];
} g_target;

static void publish_target(void)
{
    if (!g_frame)
        return;
    g_frame->target_seq++;                  /* odd: a write is in progress */
    MemoryBarrier();
    g_frame->target_obj    = g_target.obj;
    g_frame->target_npc_id = g_target.npc_id;
    g_frame->target_level  = g_target.level;
    g_frame->target_cur_hp = g_target.cur_hp;
    g_frame->target_max_hp = g_target.max_hp;
    g_frame->target_hostile = g_target.hostile;
    lstrcpynA(g_frame->target_name, g_target.name, sizeof(g_frame->target_name));
    MemoryBarrier();
    g_frame->target_seq++;                  /* even: consistent again */
}

static void forget_target(void)
{
    if (!g_target.obj)
        return;
    ZeroMemory(&g_target, sizeof(g_target));
    publish_target();
}

/* Copy a UTF-16LE, NUL-terminated string out of a packet as ASCII.
 *
 * Returns the offset just past the terminator so the caller can read the field after it, or -1
 * if the string runs off the end. Non-ASCII is dropped rather than mangled: these strings are
 * about to be interpolated into JavaScript by the host, and the host's own filter would reject
 * the whole name anyway. */
static int rd_utf16(const unsigned char *b, int len, int at, char *out, int cap)
{
    int n = 0;

    out[0] = '\0';
    for (; at + 1 < len; at += 2) {
        if (b[at] == 0x00 && b[at + 1] == 0x00) {
            out[n] = '\0';
            return at + 2;
        }
        if (b[at + 1] == 0x00 && b[at] >= 0x20 && b[at] <= 0x7E && n < cap - 1)
            out[n++] = (char)b[at];
    }
    return -1;                            /* no terminator; the offsets are not what we think */
}

/* The same walk as rd_utf16, transcoding to UTF-8 instead of discarding what is not ASCII.
 *
 * ONLY CHAT USES THIS, and only chat should. Every other string the DLL reads is a name out of a
 * data file the panel also has -- an item, a skill, a monster -- where the panel's own copy is
 * the one that gets drawn and losing a byte in transit costs nothing. Chat is different: the text
 * IS the payload, there is no second copy of it anywhere, and a Polish sentence with the accented
 * letters quietly removed is not a rendering nicety, it is the message arriving wrong.
 *
 * Surrogate pairs are dropped rather than combined. They cannot occur in this game's chat -- the
 * client's own input is limited to the BMP -- and half a pair encoded as though it were a
 * character would produce invalid UTF-8, which is worse than a missing glyph.
 *
 * Stops on the terminator like rd_utf16 and returns the offset after it, or -1 if there is none.
 * Truncation at `cap` never splits a sequence: a character that does not fit whole is not
 * written at all.
 */
static int rd_utf16_u8(const unsigned char *b, int len, int at, char *out, int cap)
{
    int n = 0;

    out[0] = '\0';
    for (; at + 1 < len; at += 2) {
        unsigned int c = (unsigned int)b[at] | ((unsigned int)b[at + 1] << 8);
        int need;

        if (!c) {
            out[n] = '\0';
            return at + 2;
        }
        if (c >= 0xD800u && c <= 0xDFFFu)
            continue;                     /* half a surrogate pair; see above */
        /* Control characters are dropped whatever their width. A newline in a chat line would
         * become two lines in the page and one of them attributed to the wrong person. */
        if (c < 0x20u || c == 0x7Fu)
            continue;

        need = (c < 0x80u) ? 1 : (c < 0x800u) ? 2 : 3;
        if (n + need >= cap)
            continue;                     /* does not fit whole; keep walking to the terminator */

        if (need == 1) {
            out[n++] = (char)c;
        } else if (need == 2) {
            out[n++] = (char)(0xC0u | (c >> 6));
            out[n++] = (char)(0x80u | (c & 0x3Fu));
        } else {
            out[n++] = (char)(0xE0u | (c >> 12));
            out[n++] = (char)(0x80u | ((c >> 6) & 0x3Fu));
            out[n++] = (char)(0x80u | (c & 0x3Fu));
        }
    }
    return -1;
}

/* ------------------------------------------------------- the world, as far as we track it
 *
 * WHAT THIS IS FOR, because the reasoning was wrong once and worth writing down.
 *
 * I told the owner Next Target and Pick Up were impossible: there is no packet meaning "target
 * the next monster", the client picks locally and only afterwards tells the server what it
 * picked. Both halves of that are true and the conclusion did not follow. The CHOICE is
 * client-side; making it needs only the positions of the things to choose between, and the
 * server sends those to us already. What follows the choice is Action (0x04) on an object id,
 * which is the same packet target-self has used since it was written.
 *
 * So this is not a workaround. It is the same thing the game client does with the same data.
 */

/* THE MULTISELL LIST (0xd0): D listId, D page, D finished, D pageSize, D entryCount, then the
 * entries.
 *
 * PER ENTRY: D entryId, D 0, D 0, C 1, H products, H ingredients, then the two runs.
 *
 *     a product     H itemId, D bodyPart, H type2, D count, H enchant, D 0, D 0   -- 22 bytes
 *     an ingredient H itemId, H type2,             D count, H enchant, D 0, D 0   -- 18 bytes
 *
 * THE TWO SIDES ARE DIFFERENT LENGTHS, which is the whole reason this parser walks rather than
 * strides: a product carries a bodyPart and an ingredient does not. Assuming one shape for both
 * would put every entry after the first at the wrong offset, and the list would still LOOK
 * plausible -- item ids that decode to real items, counts that are not absurd -- which is the
 * worst kind of wrong for a window that spends the player's materials.
 *
 * ITEM IDS ARE 16 BITS HERE. The server writes both sides with writeH, so an id above 65535
 * cannot be expressed at all -- and two of the values are not item ids: 65336 and 65436 are the
 * special "currencies" this build uses, which the page shows by id because it has no name for
 * them and inventing one would be a guess about what a server means.
 */
static void parse_multisell(const unsigned char *b, int len)
{
    unsigned int want, n = 0;
    int at = 21;

    if (len < 21 || !g_frame)
        return;
    want = rd32(b + 17);
    if (want > 4096u)
        return;

    while (n < L2CHILL_MSELL_MAX && at + 17 <= len) {
        struct l2chill_msell_entry *e = &g_frame->msell[n];
        unsigned int np, ni, i;

        e->entry_id = rd32(b + at);
        np = (unsigned int)b[at + 13] | ((unsigned int)b[at + 14] << 8);
        ni = (unsigned int)b[at + 15] | ((unsigned int)b[at + 16] << 8);
        at += 17;
        /* A guard rather than trust: these two decide how far the walk jumps, and a corrupt pair
         * would run the offset off the end of the packet. */
        if (np > 64u || ni > 64u)
            return;
        if (at + (int)(np * 22u + ni * 18u) > len)
            break;                      /* the entry does not fit; stop rather than misread */

        e->products = np;
        e->ingredients = ni;
        for (i = 0; i < np; i++) {
            const unsigned char *p = b + at + i * 22;
            if (i < L2CHILL_MSELL_PARTS) {
                e->get[i].item_id = (unsigned int)p[0] | ((unsigned int)p[1] << 8);
                e->get[i].count   = (int)rd32(p + 8);
                e->get[i].enchant = (int)((unsigned int)p[12] | ((unsigned int)p[13] << 8));
            }
        }
        at += (int)(np * 22u);
        for (i = 0; i < ni; i++) {
            const unsigned char *p = b + at + i * 18;
            if (i < L2CHILL_MSELL_PARTS) {
                e->give[i].item_id = (unsigned int)p[0] | ((unsigned int)p[1] << 8);
                e->give[i].count   = (int)rd32(p + 4);
                e->give[i].enchant = (int)((unsigned int)p[8] | ((unsigned int)p[9] << 8));
            }
        }
        at += (int)(ni * 18u);
        n++;
    }

    g_frame->msell_seq++;
    MemoryBarrier();
    g_frame->msell_list_id = rd32(b + 1);
    g_frame->msell_page     = (int)rd32(b + 5);
    g_frame->msell_finished = (int)rd32(b + 9);
    g_frame->msell_count    = n;
    g_frame->msell_dropped  = (want > n) ? (want - n) : 0;
    MemoryBarrier();
    g_frame->msell_seq++;
    log_line("multisell: list %u page %d, %u entries%s", g_frame->msell_list_id,
             g_frame->msell_page, n, g_frame->msell_dropped ? " (tail dropped)" : "");
}

static void forget_multisell(void)
{
    if (!g_frame || !g_frame->msell_count)
        return;
    g_frame->msell_seq++;
    MemoryBarrier();
    g_frame->msell_count = 0;
    g_frame->msell_dropped = 0;
    MemoryBarrier();
    g_frame->msell_seq++;
}

/* THE NPC SHOP: BuyList (0x11) and SellList (0x10).
 *
 * BOTH ARE THE SAME 32-BYTE RECORD after a five-byte head that differs only in what the second D
 * means -- a list id on the buy side, a lease npc on the sell side:
 *
 *     H type1, D objectId, D itemId, D count, H type2, H 0,
 *     D bodyPart, H enchant, H 0, H 0, D price
 *
 * THE DECLARED COUNT IS AN UPPER BOUND, NOT A PROMISE. BuyList writes the array length and then
 * skips any row whose count is zero, so a list can end early -- the same shape as ItemList's
 * null skip, which is the bug that ate a whole packet once. So this reads while records fit and
 * trusts the length of what arrived over the number in the header.
 *
 * AND THE SELL SIDE'S PRICE IS CONDITIONAL. SellList writes it only when there is no lease, so a
 * leased shop's rows are 28 bytes rather than 32 -- a stride that depends on a field the packet
 * does not carry. The length decides: if the records do not fit at 32 and do fit at 28, it is
 * the short form and the price is unknown rather than misread as somebody else's bodyPart.
 */
static void parse_shop(const unsigned char *b, int len, int kind)
{
    unsigned int want, n = 0;
    int at = 11, stride = 32;

    if (len < 11 || !g_frame)
        return;
    want = (unsigned int)b[9] | ((unsigned int)b[10] << 8);
    if (want > 4096u)
        return;

    if (kind == L2CHILL_SHOP_SELL && (int)(at + want * 32u) > len &&
        (int)(at + want * 28u) <= len)
        stride = 28;

    while (n < L2CHILL_SHOP_MAX && at + stride <= len) {
        struct l2chill_shop_item *it = &g_frame->shop[n];
        it->obj_id    = rd32(b + at + 2);
        it->item_id   = rd32(b + at + 6);
        it->count     = (int)rd32(b + at + 10);
        it->body_part = rd32(b + at + 16);
        it->enchant   = (int)((unsigned int)b[at + 20] | ((unsigned int)b[at + 21] << 8));
        it->price     = (stride == 32) ? (int)rd32(b + at + 28) : -1;
        at += stride;
        n++;
        if (n >= want)
            break;
    }

    g_frame->shop_seq++;
    MemoryBarrier();
    g_frame->shop_kind    = kind;
    g_frame->shop_list_id = rd32(b + 5);
    g_frame->shop_money   = (int)rd32(b + 1);
    g_frame->shop_count   = n;
    g_frame->shop_dropped = (want > n) ? (want - n) : 0;
    MemoryBarrier();
    g_frame->shop_seq++;
    log_line("shop: %s list %u, %u lines%s", kind == L2CHILL_SHOP_BUY ? "buy" : "sell",
             g_frame->shop_list_id, n, g_frame->shop_dropped ? " (tail dropped)" : "");
}

/* THE SHOP IS SHUT. Sent when the player walks away or the window is closed -- a price list from
 * a shop that is no longer in front of you is worse than none, because every button on it would
 * still look pressable. */
static void forget_shop(void)
{
    if (!g_frame || g_frame->shop_kind == L2CHILL_SHOP_NONE)
        return;
    g_frame->shop_seq++;
    MemoryBarrier();
    g_frame->shop_kind = L2CHILL_SHOP_NONE;
    g_frame->shop_count = 0;
    g_frame->shop_dropped = 0;
    MemoryBarrier();
    g_frame->shop_seq++;
}

/* THE RADAR, which publishes what these caches already hold rather than parsing anything new.
 *
 * NEAREST FIRST, AND ONLY 64. A town square holds hundreds of objects and a radar showing all of
 * them is a smear; the close ones are the ones a player is deciding about, and "nearest" is a
 * sort this file already does to answer Next Target.
 *
 * A SELECTION SORT over a small array, on purpose. It runs once per publish against at most a
 * few thousand cache slots, and the alternative -- keeping the caches sorted as things move --
 * would put a reorder on the movement path, which is the hottest thing here.
 *
 * DEAD NPCs ARE KEPT and flagged. A corpse is worth seeing: it is where the fight was, it may
 * still be lootable, and hiding it would make the radar disagree with the screen.
 */
static int radar_further(const struct l2chill_blip *a, const struct l2chill_blip *b, int ox, int oy)
{
    /* Squared distance, in doubles because a coordinate difference of 20000 squared and summed
     * overflows a 32-bit int -- and this file has been bitten by exactly that before. */
    double adx = (double)a->x - ox, ady = (double)a->y - oy;
    double bdx = (double)b->x - ox, bdy = (double)b->y - oy;
    return (adx * adx + ady * ady) > (bdx * bdx + bdy * bdy);
}

/* THE WORLD WE SAW, forgotten. Ground items, monsters and players are cached by object id and only
 * ever removed by a DeleteObject / GetItem for that id -- which a session that ended never sends.
 * After a disconnect and a relog the drops that were on the ground when the line went stayed on
 * the radar for good, and the bot walked into the same empty spot to pick them up again and again
 * (2026-10-23). Whatever is really still there, the server sends again as we enter the world.
 * Called on every new connection and on the character-selection list (0x13). */
static void forget_world(const char *why)
{
    int had = 0;
    unsigned int i;

    for (i = 0; i < L2_GROUND_CACHE; i++)
        had += g_ground[i].obj ? 1 : 0;
    ZeroMemory(g_ground, sizeof(g_ground));
    ZeroMemory(g_npc_cache, sizeof(g_npc_cache));
    ZeroMemory(g_players, sizeof(g_players));
    if (g_frame) {
        g_frame->radar_seq++;
        MemoryBarrier();
        g_frame->radar_count = 0;
        MemoryBarrier();
        g_frame->radar_seq++;
    }
    log_line("world forgotten (%s): %d ground item(s) dropped from the radar", why, had);
}

static void publish_radar(void)
{
    static struct l2chill_blip found[L2CHILL_RADAR_MAX + 1];
    unsigned int n = 0, i;
    int ox, oy;

    if (!g_frame || !g_vitals.have)
        return;
    ox = g_vitals.x;
    oy = g_vitals.y;

    /* ORDER MATTERS. The radar is a fixed L2CHILL_RADAR_MAX slots. Ground items (drops) are few
     * but the loot loop depends on them, so they go in FIRST -- otherwise a dense-monster area fills
     * every slot with npcs and the bot sees no drops at all. Items are capped at half the radar so a
     * huge ground cache can't starve npcs the other way. Then players, then npcs fill whatever is
     * left, keeping the nearest among THEMSELVES (the eviction must not throw out an item/player). */
    /* The NEAREST drops, not the first ones in the cache: slot order put drops from a town we had
     * left into all 32 item slots and none from our feet (2026-09-28). Far drops are forgotten
     * here too (see L2_GROUND_FORGET). A selection by distance -- the cache is 96 entries. */
    {
        static unsigned char taken[L2_GROUND_CACHE];
        unsigned int k;

        for (i = 0; i < L2_GROUND_CACHE; i++) {
            taken[i] = 0;
            if (g_ground[i].obj && ground_d2(i) > L2_GROUND_FORGET * L2_GROUND_FORGET)
                g_ground[i].obj = 0;
        }
        for (k = 0; k < (L2CHILL_RADAR_MAX / 2); k++) {
            unsigned int best = L2_GROUND_CACHE;
            double bd = 0.0;
            for (i = 0; i < L2_GROUND_CACHE; i++) {
                double d;
                if (!g_ground[i].obj || taken[i])
                    continue;
                d = ground_d2(i);
                if (best == L2_GROUND_CACHE || d < bd) { best = i; bd = d; }
            }
            if (best == L2_GROUND_CACHE)
                break;
            taken[best] = 1;
            found[n].obj  = g_ground[best].obj;
            found[n].x    = g_ground[best].x;
            found[n].y    = g_ground[best].y;
            found[n].z    = g_ground[best].z;
            found[n].kind = L2CHILL_BLIP_ITEM;
            found[n].dead = 0;
            found[n].type_id = g_ground[best].item_id;                   /* v48: resolve item name */
            found[n].name[0] = 0;
            n++;
        }
    }
    for (i = 0; i < L2_PLAYER_CACHE && n < L2CHILL_RADAR_MAX; i++) {
        if (!g_players[i].obj)
            continue;
        found[n].obj  = g_players[i].obj;
        found[n].x    = g_players[i].x;
        found[n].y    = g_players[i].y;
        found[n].z    = g_players[i].z;
        found[n].kind = L2CHILL_BLIP_PLAYER;
        found[n].dead = 0;
        found[n].type_id = 0;                                              /* v48: players have no id */
        lstrcpynA(found[n].name, g_players[i].name, sizeof(found[n].name));
        n++;
    }
    {
        unsigned int npc_start = n;   /* eviction below stays within the npc block, sparing items */
        for (i = 0; i < L2_NPC_CACHE; i++) {
            struct npc_seen *e = &g_npc_cache[i];
            if (!e->obj)
                continue;
            found[n].obj  = e->obj;
            found[n].x    = e->x;
            found[n].y    = e->y;
            found[n].z    = e->z;
            found[n].kind = e->hostile ? L2CHILL_BLIP_HOSTILE : L2CHILL_BLIP_NPC;
            found[n].dead = e->dead;
            found[n].type_id = e->npc_id;                                /* v48 */
            lstrcpynA(found[n].name, e->name, sizeof(found[n].name));    /* server name / title */
            if (n < L2CHILL_RADAR_MAX) { n++; continue; }
            {   /* Full: keep this npc only if it beats the worst OTHER npc, which it replaces. */
                unsigned int worst = npc_start, k;
                if (npc_start >= L2CHILL_RADAR_MAX)
                    continue;                       /* items+players filled it; no npc room */
                for (k = npc_start + 1; k < n; k++)
                    if (radar_further(&found[k], &found[worst], ox, oy)) worst = k;
                if (radar_further(&found[worst], &found[n], ox, oy)) found[worst] = found[n];
            }
        }
    }

    g_frame->radar_seq++;
    MemoryBarrier();
    g_frame->radar_x       = ox;
    g_frame->radar_y       = oy;
    g_frame->radar_z       = g_vitals.z;
    g_frame->radar_heading = g_vitals.heading;
    for (i = 0; i < n; i++)
        g_frame->radar[i] = found[i];
    g_frame->radar_count = n;
    MemoryBarrier();
    g_frame->radar_seq++;
}

static void forget_object(unsigned int obj)
{
    struct npc_seen *n = &g_npc_cache[obj % L2_NPC_CACHE];
    struct player_seen *pl = &g_players[obj % L2_PLAYER_CACHE];
    unsigned int i;

    if (n->obj == obj)
        n->obj = 0;
    if (pl->obj == obj)
        pl->obj = 0;
    for (i = 0; i < L2_GROUND_CACHE; i++)
        if (g_ground[i].obj == obj) {
            g_ground[i].obj = 0;
            break;
        }
}

/* SpawnItem (0x0b) and DropItem (0x0c) are the same record with a different prefix: DropItem
 * names the character who dropped it first, so everything after sits four bytes later. Passing
 * the offset in rather than writing the parser twice. */
static void remember_ground_item(const unsigned char *b, int len, int at)
{
    unsigned int obj, i, free_slot = L2_GROUND_CACHE;

    if (len < at + 20)
        return;
    obj = rd32(b + at);
    if (!obj)
        return;

    for (i = 0; i < L2_GROUND_CACHE; i++) {
        if (g_ground[i].obj == obj) { free_slot = i; break; }
        if (!g_ground[i].obj && free_slot == L2_GROUND_CACHE) free_slot = i;
    }
    /* A FULL table evicts the drop FARTHEST from us. It used to throw the NEW drop away -- and a
     * table full of drops from a town we had left (2026-09-28) meant no drop at our feet was ever
     * recorded: the character killed and never looted. The far one is the one we cannot pick up. */
    if (free_slot >= L2_GROUND_CACHE) {
        double worst = -1.0;
        if (!g_vitals.have)
            return;
        for (i = 0; i < L2_GROUND_CACHE; i++) {
            const double d = ground_d2(i);
            if (d > worst) { worst = d; free_slot = i; }
        }
        if (free_slot >= L2_GROUND_CACHE)
            return;
    }

    g_ground[free_slot].obj = obj;
    g_ground[free_slot].item_id = rd32(b + at + 4);
    g_ground[free_slot].x = (int)rd32(b + at + 8);
    g_ground[free_slot].y = (int)rd32(b + at + 12);
    g_ground[free_slot].z = (int)rd32(b + at + 16);
}

/* Keep a cached position current. The object may be us, a monster, or nothing we track. */
static void move_object(unsigned int obj, int x, int y, int z)
{
    struct npc_seen *n;

    if (!obj)
        return;
    if (g_vitals.have && obj == g_vitals.obj_id) {
        g_vitals.x = x;
        g_vitals.y = y;
        g_vitals.z = z;
        return;
    }
    n = &g_npc_cache[obj % L2_NPC_CACHE];
    if (n->obj == obj) {
        n->x = x;
        n->y = y;
        n->z = z;
    }
    {
        struct player_seen *pl = &g_players[obj % L2_PLAYER_CACHE];
        if (pl->obj == obj) {
            pl->x = x;
            pl->y = y;
            pl->z = z;
        }
    }
}

/* The name of whoever is targeted, or NULL when the target is not a player we have seen.
 *
 * NULL rather than an empty string on purpose: every caller turns this into a packet that names
 * a person, and "" is a name the server would look up and fail to find, which reads to the
 * player as the action being broken rather than as nothing being targeted. */
static const char *target_player_name(void)
{
    struct player_seen *pl;

    if (!g_target.obj)
        return NULL;
    pl = &g_players[g_target.obj % L2_PLAYER_CACHE];
    if (pl->obj != g_target.obj || !pl->name[0])
        return NULL;
    return pl->name;
}

static void mark_dead(unsigned int obj)
{
    struct npc_seen *n = &g_npc_cache[obj % L2_NPC_CACHE];

    if (n->obj == obj)
        n->dead = 1;
}

/* dead AND sweepable (spoil landed -> blue-glow corpse). Encoded in the existing `dead` field as 2
 * so no radar-blip layout changes: bool(dead) stays True everywhere, the bot reads dead==2 as
 * 'sweepable'. Called right after mark_dead when the Die packet's sweepable flag is set. */
static void mark_sweepable(unsigned int obj)
{
    struct npc_seen *n = &g_npc_cache[obj % L2_NPC_CACHE];

    if (n->obj == obj)
        n->dead = 2;
}

/* Squared distance from the player, in game units, as a double.
 *
 * SQUARED, so there is no square root and no need for one -- nothing here compares a distance
 * to anything but another distance. A double because the coordinates are full 32-bit ints and
 * two of them multiplied overflow an int long before the map does. */
static double dist2_from_player(int x, int y, int z)
{
    const double dx = (double)x - (double)g_vitals.x;
    const double dy = (double)y - (double)g_vitals.y;
    const double dz = (double)z - (double)g_vitals.z;

    return dx * dx + dy * dy + dz * dz;
}

/* The nearest live hostile that is not already the target, or 0.
 *
 * NOT ALREADY THE TARGET is what makes it "next" rather than "nearest": pressing it repeatedly
 * with one monster in front of you should not keep re-selecting the same one. With two in range
 * it alternates, which is what the client's own key does.
 *
 * The range bound is deliberate. Our knowledge of a monster is as old as the last packet about
 * it, and something 3000 units away has had every chance to move; offering it would target
 * empty ground. 1500 is inside the client's own knownlist radius. */
#define L2_TARGET_RANGE2  (1500.0 * 1500.0)

static unsigned int nearest_hostile(void)
{
    unsigned int i, best = 0;
    double best_d = L2_TARGET_RANGE2;

    if (!g_vitals.have)
        return 0;
    for (i = 0; i < L2_NPC_CACHE; i++) {
        const struct npc_seen *n = &g_npc_cache[i];
        double d;
        if (!n->obj || n->dead || !n->hostile)
            continue;
        if (n->obj == g_target.obj)
            continue;
        d = dist2_from_player(n->x, n->y, n->z);
        if (d < best_d) {
            best_d = d;
            best = n->obj;
        }
    }
    return best;
}

/* The nearest thing on the ground, or 0. Range-bounded for the same reason, and tighter: the
 * server refuses a pick-up beyond its own interaction distance anyway. */
#define L2_PICKUP_RANGE2  (900.0 * 900.0)

static unsigned int nearest_ground_item(void)
{
    unsigned int i, best = 0;
    double best_d = L2_PICKUP_RANGE2;

    if (!g_vitals.have)
        return 0;
    for (i = 0; i < L2_GROUND_CACHE; i++) {
        double d;
        if (!g_ground[i].obj)
            continue;
        d = dist2_from_player(g_ground[i].x, g_ground[i].y, g_ground[i].z);
        if (d < best_d) {
            best_d = d;
            best = g_ground[i].obj;
        }
    }
    return best;
}

/* ------------------------------------------------------------------ the pet or servitor
 *
 * Five packets, and the awkward one is PetInfo: it carries the name and the title as two
 * consecutive writeS in the MIDDLE, so every field after them -- hp, mp, feed, level, experience
 * and all ten stats -- sits at an offset that depends on how long the pet's name is. There is no
 * fixed offset to hard-code and no way to skip ahead; both strings have to be walked.
 *
 * PetStatusUpdate has the same shape with a trap in it: its string at offset 21 is the OWNER's
 * name, not the pet's. Reading it as the pet's would put a player's name in the window and,
 * worse, land every following field correctly anyway -- so the only symptom would be the wrong
 * name, which looks like a cosmetic bug rather than a parser that does not know what it is
 * reading.
 */
static struct {
    unsigned int obj;                   /* 0 = nothing summoned */
    unsigned int npc_id;
    int summon;                         /* 1 servitor, 0 pet */
    int level;
    int cur_hp, max_hp, cur_mp, max_mp;
    int fed, max_fed;
    unsigned int exp_lo, exp_hi, expthis_lo, expthis_hi, expnext_lo, expnext_hi;
    int weight, max_weight;
    int p_atk, p_def, m_atk, m_def, acc, eva, crit, speed, atk_spd, cast_spd;
    char name[32];
    unsigned int item_count;
    struct {
        unsigned int obj_id, item_id, body_part;
        int count, enchant, equipped;
    } items[L2CHILL_PET_ITEM_MAX];
    /* Held ACROSS the packets that do not carry it. PetInfo and PetStatusUpdate say nothing
     * about effects, and PartySpelled says nothing about hp -- they arrive independently, so the
     * effects have to survive every pet packet that is not PartySpelled. Cleared with the rest
     * of this struct when the pet goes away, which is the only time they are certainly wrong. */
    unsigned int effect_count;
    struct {
        unsigned int skill_id;
        int level, seconds;
    } effects[L2CHILL_PET_EFFECT_MAX];
} g_pet;

static unsigned int g_pet_show;         /* bumped on every PetStatusShow */

/* Step over a writeS: UTF-16LE then a two-byte NUL. Returns the offset after it, or -1.
 *
 * Deliberately separate from rd_utf16, which also DECODES and rejects anything that is not
 * printable ASCII. That rejection is right when the string is the thing you want and wrong here,
 * where the string is only in the way -- a title with a character we cannot render must not stop
 * us reaching the hit points behind it. */
static int skip_utf16(const unsigned char *b, int len, int at)
{
    while (at + 1 < len) {
        if (b[at] == 0x00 && b[at + 1] == 0x00)
            return at + 2;
        at += 2;
    }
    return -1;
}

/* PetInfo (0xb1). The whole state, and the only packet carrying the pet's name or its stats. */
static void parse_pet_info(const unsigned char *b, int len)
{
    int at;
    unsigned int obj;

    if (len < 127)
        return;
    obj = rd32(b + 5);
    if (!obj)
        return;

    /* summonType is at offset 1 and is 2 for a PET, 1 for a servitor. Note that PartySpelled
     * uses the opposite convention for the same idea; they are not the same constant and must
     * not be shared. */
    g_pet.summon = (rd32(b + 1) == 1u);
    g_pet.obj = obj;
    /* templateId is biased by 1000000, as in NpcInfo. Guarded rather than subtracted blindly. */
    {
        const unsigned int tid = rd32(b + 9);
        g_pet.npc_id = (tid >= 1000000u) ? (tid - 1000000u) : 0u;
    }

    if (rd_utf16(b, len, 126, g_pet.name, sizeof(g_pet.name)) < 0)
        g_pet.name[0] = 0;              /* unreadable is not fatal; the rest still parses */

    at = skip_utf16(b, len, 126);       /* past the name */
    if (at < 0)
        return;
    at = skip_utf16(b, len, at);        /* past the title */
    if (at < 0 || at + 134 > len)
        return;

    g_pet.fed        = (int)rd32(b + at + 12);
    g_pet.max_fed    = (int)rd32(b + at + 16);
    g_pet.cur_hp     = (int)rd32(b + at + 20);
    g_pet.max_hp     = (int)rd32(b + at + 24);
    g_pet.cur_mp     = (int)rd32(b + at + 28);
    g_pet.max_mp     = (int)rd32(b + at + 32);
    g_pet.level      = (int)rd32(b + at + 40);
    g_pet.exp_lo     = rd32(b + at + 44);
    g_pet.exp_hi     = rd32(b + at + 48);
    g_pet.expthis_lo = rd32(b + at + 52);
    g_pet.expthis_hi = rd32(b + at + 56);
    g_pet.expnext_lo = rd32(b + at + 60);
    g_pet.expnext_hi = rd32(b + at + 64);
    g_pet.weight     = (int)rd32(b + at + 68);
    g_pet.max_weight = (int)rd32(b + at + 72);
    g_pet.p_atk      = (int)rd32(b + at + 76);
    g_pet.p_def      = (int)rd32(b + at + 80);
    g_pet.m_atk      = (int)rd32(b + at + 84);
    g_pet.m_def      = (int)rd32(b + at + 88);
    g_pet.acc        = (int)rd32(b + at + 92);
    g_pet.eva        = (int)rd32(b + at + 96);
    g_pet.crit       = (int)rd32(b + at + 100);
    g_pet.speed      = (int)rd32(b + at + 104);
    g_pet.atk_spd    = (int)rd32(b + at + 108);
    g_pet.cast_spd   = (int)rd32(b + at + 112);
}

/* PetStatusUpdate (0xb5). The frequent one: hp, mp, feed, level and experience, no stats. */
static void parse_pet_status(const unsigned char *b, int len)
{
    int at;
    unsigned int obj;

    if (len < 24)
        return;
    obj = rd32(b + 5);
    if (!obj)
        return;
    g_pet.summon = (rd32(b + 1) == 1u);
    g_pet.obj = obj;

    /* THE OWNER'S NAME, not the pet's. Stepped over, never stored. */
    at = skip_utf16(b, len, 21);
    if (at < 0 || at + 52 > len)
        return;

    g_pet.fed        = (int)rd32(b + at + 0);
    g_pet.max_fed    = (int)rd32(b + at + 4);
    g_pet.cur_hp     = (int)rd32(b + at + 8);
    g_pet.max_hp     = (int)rd32(b + at + 12);
    g_pet.cur_mp     = (int)rd32(b + at + 16);
    g_pet.max_mp     = (int)rd32(b + at + 20);
    g_pet.level      = (int)rd32(b + at + 24);
    g_pet.exp_lo     = rd32(b + at + 28);
    g_pet.exp_hi     = rd32(b + at + 32);
    g_pet.expthis_lo = rd32(b + at + 36);
    g_pet.expthis_hi = rd32(b + at + 40);
    g_pet.expnext_lo = rd32(b + at + 44);
    g_pet.expnext_hi = rd32(b + at + 48);
}

/* PetItemList (0xB2): H count, then 28 bytes each. Only ever sent for a real pet -- receiving
 * one is itself proof that this is not a servitor. */
static void parse_pet_items(const unsigned char *b, int len)
{
    unsigned int n, i;

    if (len < 3)
        return;
    n = (unsigned int)(b[1] | (b[2] << 8));
    if (n > L2CHILL_PET_ITEM_MAX)
        n = L2CHILL_PET_ITEM_MAX;

    for (i = 0; i < n; i++) {
        const unsigned char *e = b + 3 + (size_t)i * 28;
        if ((int)(3 + (i + 1) * 28) > len)
            break;
        g_pet.items[i].obj_id    = rd32(e + 2);
        g_pet.items[i].item_id   = rd32(e + 6);
        g_pet.items[i].count     = (int)rd32(e + 10);
        g_pet.items[i].equipped  = (int)(e[18] | (e[19] << 8));
        g_pet.items[i].body_part = rd32(e + 20);
        g_pet.items[i].enchant   = (int)(e[24] | (e[25] << 8));
    }
    g_pet.item_count = i;
    g_pet.summon = 0;                   /* a servitor never gets this packet */
}

/* PetInventoryUpdate (0xb3). THIRTY bytes an entry, not twenty-eight: it carries a leading
 * `change` short that PetItemList does not. Sharing one reader between the two would misread
 * every field by two bytes, which is the kind of thing that reads as "the pet's bag shows
 * nonsense" long after the change that caused it. */
static void parse_pet_inv_update(const unsigned char *b, int len)
{
    unsigned int n, i;

    if (len < 3)
        return;
    n = (unsigned int)(b[1] | (b[2] << 8));

    for (i = 0; i < n; i++) {
        const unsigned char *e = b + 3 + (size_t)i * 30;
        unsigned int change, obj, j, at = L2CHILL_PET_ITEM_MAX;
        if ((int)(3 + (i + 1) * 30) > len)
            break;
        change = (unsigned int)(e[0] | (e[1] << 8));
        obj = rd32(e + 4);
        if (!obj)
            continue;

        for (j = 0; j < g_pet.item_count; j++)
            if (g_pet.items[j].obj_id == obj) { at = j; break; }

        if (change == 3u) {                                  /* removed */
            if (at < g_pet.item_count) {
                for (j = at; j + 1 < g_pet.item_count; j++)
                    g_pet.items[j] = g_pet.items[j + 1];
                g_pet.item_count--;
            }
            continue;
        }
        if (at >= L2CHILL_PET_ITEM_MAX) {
            if (g_pet.item_count >= L2CHILL_PET_ITEM_MAX)
                continue;
            at = g_pet.item_count++;
        }
        g_pet.items[at].obj_id    = obj;
        g_pet.items[at].item_id   = rd32(e + 8);
        g_pet.items[at].count     = (int)rd32(e + 12);
        g_pet.items[at].equipped  = (int)(e[20] | (e[21] << 8));
        g_pet.items[at].body_part = rd32(e + 22);
        g_pet.items[at].enchant   = (int)(e[26] | (e[27] << 8));
    }
}

/* PetDelete (0xb6). The window's close trigger. */
static void parse_pet_delete(const unsigned char *b, int len)
{
    if (len < 9)
        return;
    if (rd32(b + 5) != g_pet.obj)
        return;                         /* not the one we are showing */
    ZeroMemory(&g_pet, sizeof(g_pet));
}

/* HennaInfo (0xe4): C INT, C STR, C CON, C MEN, C DEX, C WIT, D slots, D count, then a D symbol
 * id and a D per equipped dye.
 *
 * THE ORDER IS NOT THE ORDER THE SHEET SHOWS. The packet writes INT first and the panel reads
 * STR first, so this maps by name rather than by position -- reading them in sheet order would
 * put the intelligence bonus on strength and still look entirely plausible, which is the kind of
 * wrong that survives review.
 */
/* A dye's contribution, which is ONE SIGNED BYTE.
 *
 * HennaInfo writes each of the six with writeC, and a dye that lowers a stat writes a negative
 * number -- every dye in this game raises one attribute and lowers another, so the negative case
 * is not an edge, it is half of every dye ever equipped. Read as an unsigned byte, -10 comes back
 * as 246 and the sheet showed "-219 +246" where it meant "31 -10". Reported on a Spellhowler.
 *
 * The values are small by design: +4/-4 is a common dye and the game caps the total, so a byte is
 * ample and the sign is the only thing that needed saying. */
static int rd_s8(unsigned char v)
{
    return (v > 127) ? (int)v - 256 : (int)v;
}

static void parse_henna_info(const unsigned char *b, int len)
{
    if (len < 15)
        return;
    g_dye.int_ = rd_s8(b[1]);
    g_dye.str  = rd_s8(b[2]);
    g_dye.con  = rd_s8(b[3]);
    g_dye.men  = rd_s8(b[4]);
    g_dye.dex  = rd_s8(b[5]);
    g_dye.wit  = rd_s8(b[6]);
    /* b+7 is a slot count the client ignores; the real number of symbols follows it. */
    g_dye.count = (int)rd32(b + 11);
    if (g_dye.count < 0 || g_dye.count > 8)
        g_dye.count = 0;
}

/* PartySpelled (0xee): D subject, D objectId, D count, then per effect D skillId, H level,
 * D seconds.
 *
 * THE SUBJECT FIELD IS THE WHOLE REASON THIS WORKS. 0 is a player, 1 an L2PetInstance, 2 an
 * L2SummonInstance -- and the server builds one of these for a summon UNCONDITIONALLY, where a
 * player only gets one while in a party. So a summon's buffs have been arriving all along, for
 * every owner, in a packet we were not reading.
 *
 * A player's row is ignored here rather than parsed and thrown away later: the party window
 * draws its members from the roster packets, and the character's own buffs come from
 * MagicEffectIcons, so nothing in this build wants subject 0.
 *
 * The object id is checked against the pet we are tracking. An owner can be in a party with
 * somebody whose OWN summon is spelled, and those packets reach us too -- without the test the
 * pet window would show a stranger's buffs on our wolf, which is the kind of wrong that looks
 * like a timing bug rather than a missing comparison.
 *
 * SECONDS, NOT MILLISECONDS. The server divides by 1000 on the way out of this packet and does
 * not for the character's own effects, so the two paths genuinely differ. Storing whichever
 * happened to arrive would give a wolf buffs lasting a thousand times too long.
 */
/* Defined with the party's own state, several hundred lines below: this reader sits above the
 * roster it now has to look into. Declared rather than moved because the roster parser and the
 * struct it fills belong together, and a reader is the cheaper of the two to reach across to. */
static void party_spelled(unsigned int obj, const unsigned char *e, int len, unsigned int count);

static void parse_party_spelled(const unsigned char *b, int len)
{
    unsigned int subject, obj, count, i;
    int at;

    if (len < 13)
        return;
    /* THE SUBJECT FIELD, and the value that was wrong here from the day it was written.
     *
     * PartySpelled.java writes it as: L2SummonInstance -> 2, L2PetInstance -> 1, and ANYTHING
     * ELSE -> 0. A party member is an L2PcInstance, so a player's effects arrive as subject ZERO,
     * and this line used to refuse anything that was not 1 or 2 -- with a comment calling 1 "a
     * player's". 1 is a PET. So every party member's buff list was dropped one branch before it
     * was stored, which is why the icon row the last commit built stayed empty in game while the
     * summon card it was modelled on worked perfectly: the summon is subject 2.
     *
     * The subject is now checked only for being one of the three the packet can carry. WHOSE
     * effects these are was never really its job -- the object id that follows says that, and the
     * routing below has always been by id. */
    subject = rd32(b + 1);
    if (subject > 2u)
        return;                         /* not a subject this packet defines; a misread */
    obj = rd32(b + 5);

    count = rd32(b + 9);
    if (count > 512u)
        return;                         /* a length that absurd is a misread, not a buff list */

    /* THE SUMMON, as before. */
    if (g_pet.obj && obj == g_pet.obj) {
        at = 13;
        for (i = 0; i < count && i < L2CHILL_PET_EFFECT_MAX; i++) {
            if (at + 10 > len)
                break;                  /* truncated: keep what parsed rather than the lot */
            g_pet.effects[i].skill_id = rd32(b + at);
            g_pet.effects[i].level    = (int)rd16(b + at + 4);
            g_pet.effects[i].seconds  = (int)rd32(b + at + 6);
            at += 10;
        }
        g_pet.effect_count = i;
        return;
    }

    /* AND NOW A PARTY MEMBER, which this used to return early on.
     *
     * The old line read "a player's, and nothing here wants those", and that was true when the
     * only consumer was the summon card. It is why the party window could show everyone's health
     * and never whether any of them was buffed -- the packet was arriving the whole time and
     * being dropped one branch before it was stored.
     *
     * Handed to a function further down the file because the party's own state is declared there,
     * next to the roster parser that fills it. */
    party_spelled(obj, b + 13, len - 13, count);
}

/* ---- FISHING (farm-brain fishing mode) ---------------------------------------------------------
 * The ExFishing* family as L2J Interlude lays it out (body[0] = 0xFE, body[1..2] = sub-opcode):
 *   0x13 ExFishingStart        D fisherObj D fishType D x D y D z C nightLure ...
 *   0x14 ExFishingEnd          D fisherObj C win
 *   0x15 ExFishingStartCombat  D fisherObj D time D fishHp C hpMode C lureType C deceptiveMode
 *   0x16 ExFishingHpRegen      D fisherObj D time D fishHp C hpMode C goodUse C anim D penalty C hpBarColor
 * Every read is length-guarded, so a MythicLand layout quirk can only yield wrong VALUES, never an
 * out-of-bounds read. tools/fish_probe.py shows the values live so they can be validated first. */
static struct {
    int state, obj, type, hp, time, mode, good, anim, penalty, color, deceptive, lure, win;
    int x, y, z;
    unsigned int updates;
} g_fish;

/* ---- AGGRO (farm brain) -------------------------------------------------------------------
 * Attack (0x05): D attackerObj, D targetObj, D damage, C flags, D x, D y, D z, H extraHits,
 * then per extra hit D targetObj, D damage, C flags. MagicSkillUse (0x48): D caster, D target.
 * Only hits whose TARGET is us or our summon are recorded -- that is the whole question the
 * brain asks ("who is on me / on the cat"), and it keeps the ring meaningful in a crowd.
 * Plus OUR OWN plain swings (attacker == us, any target, skill 0): the brain reads them as "the
 * auto-attack is running" and so clicks attack once per mob like a hand does, instead of
 * re-sending AttackRequest every second (the loudest bot signature in the packet stream). */
static struct { unsigned int total; } g_aggro;

static void record_aggro(unsigned int attacker, unsigned int target, unsigned int skill)
{
    unsigned int slot;
    const int ours = g_vitals.have && attacker == g_vitals.obj_id;

    if (!g_frame || !attacker || !target)
        return;
    if (ours) {
        if (skill)
            return;                               /* our casts go through cast_seq, not here */
    } else {
        if (!(g_vitals.have && target == g_vitals.obj_id) && !(g_pet.obj && target == g_pet.obj))
            return;
        if (g_pet.obj && attacker == g_pet.obj)
            return;                               /* the summon's self-casts (its shield) neither */
    }
    slot = g_aggro.total % L2CHILL_AGGRO_MAX;
    g_frame->aggro_seq++;
    MemoryBarrier();
    g_frame->aggro[slot][0] = attacker;
    g_frame->aggro[slot][1] = target;
    g_frame->aggro[slot][2] = skill;
    g_aggro.total++;
    g_frame->aggro_total = g_aggro.total;
    g_frame->aggro_self_obj = g_vitals.have ? g_vitals.obj_id : 0;
    MemoryBarrier();
    g_frame->aggro_seq++;
}

static void parse_attack(const unsigned char *b, int len)
{
    unsigned int attacker, extra, i;
    int at;

    if (len < 28)
        return;
    attacker = rd32(b + 1);
    record_aggro(attacker, rd32(b + 5), 0);
    extra = (unsigned int)b[26] | ((unsigned int)b[27] << 8);
    at = 28;
    for (i = 0; i < extra && i < 16 && at + 9 <= len; i++, at += 9)
        record_aggro(attacker, rd32(b + at), 0);
}

static void publish_fish(void)
{
    if (!g_frame)
        return;
    g_frame->fish_seq++;
    MemoryBarrier();
    g_frame->fish_state     = g_fish.state;
    g_frame->fish_obj       = g_fish.obj;
    g_frame->fish_type      = g_fish.type;
    g_frame->fish_hp        = g_fish.hp;
    g_frame->fish_time      = g_fish.time;
    g_frame->fish_mode      = g_fish.mode;
    g_frame->fish_good      = g_fish.good;
    g_frame->fish_anim      = g_fish.anim;
    g_frame->fish_penalty   = g_fish.penalty;
    g_frame->fish_color     = g_fish.color;
    g_frame->fish_deceptive = g_fish.deceptive;
    g_frame->fish_lure      = g_fish.lure;
    g_frame->fish_win       = g_fish.win;
    g_frame->fish_x         = g_fish.x;
    g_frame->fish_y         = g_fish.y;
    g_frame->fish_z         = g_fish.z;
    g_frame->fish_updates   = g_fish.updates;
    MemoryBarrier();
    g_frame->fish_seq++;
}

static void parse_fishing(const unsigned char *b, int len)
{
    const int at = 3;                            /* past 0xFE + the 2-byte sub-opcode */

    switch (b[1]) {
    case 0x13:                                   /* ExFishingStart: the rod is cast */
        if (len < at + 8)
            return;
        g_fish.obj  = (int)rd32(b + at);
        g_fish.type = (int)rd32(b + at + 4);
        if (len >= at + 20) {                    /* the float's landing point */
            g_fish.x = (int)rd32(b + at + 8);
            g_fish.y = (int)rd32(b + at + 12);
            g_fish.z = (int)rd32(b + at + 16);
        }
        g_fish.state = 1;
        g_fish.hp = g_fish.time = g_fish.mode = g_fish.good = g_fish.anim = 0;
        g_fish.penalty = g_fish.color = g_fish.deceptive = g_fish.lure = 0;
        g_fish.win = -1;
        break;
    case 0x14:                                   /* ExFishingEnd */
        if (len < at + 5)
            return;
        g_fish.obj = (int)rd32(b + at);
        g_fish.win = b[at + 4];
        g_fish.state = 3;
        break;
    case 0x15:                                   /* ExFishingStartCombat: a fish is on */
        if (len < at + 15)
            return;
        g_fish.obj  = (int)rd32(b + at);
        g_fish.time = (int)rd32(b + at + 4);
        g_fish.hp   = (int)rd32(b + at + 8);
        g_fish.mode = b[at + 12];
        g_fish.lure = b[at + 13];
        g_fish.deceptive = b[at + 14];
        g_fish.good = g_fish.anim = 0;
        g_fish.state = 2;
        break;
    case 0x16:                                   /* ExFishingHpRegen: one round of the minigame */
        if (len < at + 20)
            return;
        g_fish.obj     = (int)rd32(b + at);
        g_fish.time    = (int)rd32(b + at + 4);
        g_fish.hp      = (int)rd32(b + at + 8);
        g_fish.mode    = b[at + 12];
        g_fish.good    = b[at + 13];
        g_fish.anim    = b[at + 14];
        g_fish.penalty = (int)rd32(b + at + 15);
        g_fish.color   = b[at + 19];
        g_fish.state = 2;
        break;
    default:
        return;
    }
    g_fish.updates++;
    publish_fish();
}

static void publish_pet(void)
{
    unsigned int i;

    if (!g_frame)
        return;
    g_frame->pet_seq++;
    MemoryBarrier();
    g_frame->pet_obj      = g_pet.obj;
    g_frame->pet_npc_id   = g_pet.npc_id;
    g_frame->pet_summon   = g_pet.summon;
    g_frame->pet_level    = g_pet.level;
    g_frame->pet_cur_hp   = g_pet.cur_hp;
    g_frame->pet_max_hp   = g_pet.max_hp;
    g_frame->pet_cur_mp   = g_pet.cur_mp;
    g_frame->pet_max_mp   = g_pet.max_mp;
    g_frame->pet_fed      = g_pet.fed;
    g_frame->pet_max_fed  = g_pet.max_fed;
    g_frame->pet_exp_lo   = g_pet.exp_lo;
    g_frame->pet_exp_hi   = g_pet.exp_hi;
    g_frame->pet_expthis_lo = g_pet.expthis_lo;
    g_frame->pet_expthis_hi = g_pet.expthis_hi;
    g_frame->pet_expnext_lo = g_pet.expnext_lo;
    g_frame->pet_expnext_hi = g_pet.expnext_hi;
    g_frame->pet_weight     = g_pet.weight;
    g_frame->pet_max_weight = g_pet.max_weight;
    g_frame->pet_p_atk    = g_pet.p_atk;
    g_frame->pet_p_def    = g_pet.p_def;
    g_frame->pet_m_atk    = g_pet.m_atk;
    g_frame->pet_m_def    = g_pet.m_def;
    g_frame->pet_acc      = g_pet.acc;
    g_frame->pet_eva      = g_pet.eva;
    g_frame->pet_crit     = g_pet.crit;
    g_frame->pet_speed    = g_pet.speed;
    g_frame->pet_atk_spd  = g_pet.atk_spd;
    g_frame->pet_cast_spd = g_pet.cast_spd;
    lstrcpynA(g_frame->pet_name, g_pet.name, sizeof(g_frame->pet_name));
    for (i = 0; i < g_pet.item_count && i < L2CHILL_PET_ITEM_MAX; i++) {
        g_frame->pet_items[i].obj_id    = g_pet.items[i].obj_id;
        g_frame->pet_items[i].item_id   = g_pet.items[i].item_id;
        g_frame->pet_items[i].count     = g_pet.items[i].count;
        g_frame->pet_items[i].enchant   = g_pet.items[i].enchant;
        g_frame->pet_items[i].equipped  = g_pet.items[i].equipped;
        g_frame->pet_items[i].body_part = g_pet.items[i].body_part;
    }
    g_frame->pet_item_count = i;
    for (i = 0; i < g_pet.effect_count && i < L2CHILL_PET_EFFECT_MAX; i++) {
        g_frame->pet_effects[i].skill_id = g_pet.effects[i].skill_id;
        g_frame->pet_effects[i].level    = g_pet.effects[i].level;
        g_frame->pet_effects[i].seconds  = g_pet.effects[i].seconds;
    }
    g_frame->pet_effect_count = i;
    g_frame->pet_show_seq = g_pet_show;
    MemoryBarrier();
    g_frame->pet_seq++;
}

/* QuestList (0x80): H count, then a D id and a D state each. The only fixed-stride list the
 * server sends us, and the least informative -- see the note on struct l2chill_quest. */
static struct {
    unsigned int count;
    struct { unsigned int id, state; } q[L2CHILL_QUEST_MAX];
} g_quests;

static void publish_quests(void)
{
    unsigned int i;

    if (!g_frame)
        return;
    g_frame->quest_seq++;
    MemoryBarrier();
    for (i = 0; i < g_quests.count && i < L2CHILL_QUEST_MAX; i++) {
        g_frame->quests[i].id    = g_quests.q[i].id;
        g_frame->quests[i].state = g_quests.q[i].state;
    }
    g_frame->quest_count = i;
    MemoryBarrier();
    g_frame->quest_seq++;
}

static void parse_quest_list(const unsigned char *b, int len)
{
    unsigned int n, i, kept = 0;

    if (len < 3)
        return;
    n = (unsigned int)(b[1] | (b[2] << 8));
    for (i = 0; i < n && kept < L2CHILL_QUEST_MAX; i++) {
        const int at = 3 + (int)i * 8;
        unsigned int id;
        if (at + 8 > len)
            break;
        id = rd32(b + at);
        if (!id)
            continue;
        g_quests.q[kept].id    = id;
        g_quests.q[kept].state = rd32(b + at + 4);
        kept++;
    }
    g_quests.count = kept;
}

/* ---------------------------------------------------------------------- macros
 *
 * SendMacroList (0xE7) carries ONE macro per packet and a running total, so the list is
 * assembled from as many packets as the character has macros. There is no "here they all are".
 *
 * That shape decides how this parser behaves: a macro already held is REPLACED rather than
 * appended, because the server resends the whole set after every edit and appending would grow
 * the list by one copy of everything each time somebody renamed a macro.
 */
static struct {
    unsigned int count;
    unsigned int total;
    /* THE SERVER'S REVISION, and the only thing that can tell us a macro was DELETED.
     *
     * MacroList.sendUpdate bumps this once and then sends ONE PACKET PER MACRO, each carrying
     * the same revision and the full count. There is no "macro removed" packet: a deleted macro
     * is simply not mentioned in the next burst. So accumulating by id -- which is what this did
     * -- kept it forever, the count never changed, and Delete appeared to do nothing at all.
     *
     * Resetting when the revision moves rebuilds the list from each burst, which is exactly what
     * a burst is. Held across packets rather than compared per packet because every packet in
     * one burst carries the same value. */
    unsigned int rev;
    int have_rev;
    struct {
        unsigned int id;
        int icon;
        char acronym[12];
        char name[36];
        char descr[64];
        unsigned int cmd_count;
        struct { int type; unsigned int d1; int d2; char cmd[40]; }
            cmds[L2CHILL_MACRO_CMD_MAX];
    } m[L2CHILL_MACRO_MAX];
} g_macros;

static void publish_macros(void)
{
    unsigned int i, j;

    if (!g_frame)
        return;
    g_frame->macro_seq++;
    MemoryBarrier();
    for (i = 0; i < g_macros.count && i < L2CHILL_MACRO_MAX; i++) {
        g_frame->macros[i].id   = g_macros.m[i].id;
        g_frame->macros[i].icon = g_macros.m[i].icon;
        lstrcpynA(g_frame->macros[i].acronym, g_macros.m[i].acronym,
                  sizeof(g_frame->macros[i].acronym));
        lstrcpynA(g_frame->macros[i].name, g_macros.m[i].name,
                  sizeof(g_frame->macros[i].name));
        lstrcpynA(g_frame->macros[i].descr, g_macros.m[i].descr,
                  sizeof(g_frame->macros[i].descr));
        for (j = 0; j < g_macros.m[i].cmd_count && j < L2CHILL_MACRO_CMD_MAX; j++) {
            g_frame->macros[i].cmds[j].type = g_macros.m[i].cmds[j].type;
            g_frame->macros[i].cmds[j].d1   = g_macros.m[i].cmds[j].d1;
            g_frame->macros[i].cmds[j].d2   = g_macros.m[i].cmds[j].d2;
            lstrcpynA(g_frame->macros[i].cmds[j].cmd, g_macros.m[i].cmds[j].cmd,
                      sizeof(g_frame->macros[i].cmds[j].cmd));
        }
        g_frame->macros[i].cmd_count = j;
    }
    g_frame->macro_count = i;
    g_frame->macro_total = g_macros.total;
    MemoryBarrier();
    g_frame->macro_seq++;
}

static void parse_macro_list(const unsigned char *b, int len)
{
    unsigned int id, i;
    int at, slot = -1, n;

    if (len < 8)
        return;

    /* A NEW REVISION IS A NEW LIST. Reset BEFORE the count-only early return below: deleting the
     * last macro sends exactly one packet, with count 0 and nothing attached, and returning
     * early without resetting is how an emptied list kept showing its old contents. */
    {
        const unsigned int rev = rd32(b + 1);
        if (!g_macros.have_rev || rev != g_macros.rev) {
            g_macros.rev = rev;
            g_macros.have_rev = 1;
            g_macros.count = 0;
        }
    }

    g_macros.total = b[6];
    if (!b[7])
        return;                         /* a count-only packet: nothing attached */
    if (len < 12)
        return;

    id = rd32(b + 8);
    if (!id)
        return;

    for (i = 0; i < g_macros.count; i++)
        if (g_macros.m[i].id == id) { slot = (int)i; break; }
    if (slot < 0) {
        if (g_macros.count >= L2CHILL_MACRO_MAX)
            return;
        slot = (int)g_macros.count++;
    }
    ZeroMemory(&g_macros.m[slot], sizeof(g_macros.m[slot]));
    g_macros.m[slot].id = id;

    at = 12;
    if (rd_utf16(b, len, at, g_macros.m[slot].name, sizeof(g_macros.m[slot].name)) < 0)
        g_macros.m[slot].name[0] = 0;
    at = skip_utf16(b, len, at);
    if (at < 0) return;
    if (rd_utf16(b, len, at, g_macros.m[slot].descr, sizeof(g_macros.m[slot].descr)) < 0)
        g_macros.m[slot].descr[0] = 0;
    at = skip_utf16(b, len, at);
    if (at < 0) return;
    if (rd_utf16(b, len, at, g_macros.m[slot].acronym, sizeof(g_macros.m[slot].acronym)) < 0)
        g_macros.m[slot].acronym[0] = 0;
    at = skip_utf16(b, len, at);
    if (at < 0 || at + 2 > len) return;

    g_macros.m[slot].icon = b[at];
    n = b[at + 1];
    at += 2;

    for (i = 0; i < (unsigned int)n && i < L2CHILL_MACRO_CMD_MAX; i++) {
        int after;
        if (at + 7 > len)
            break;
        /* C entry, C type, D d1, C d2, S command -- the entry index is the server's own
         * ordering and is not stored: the array position already is it. */
        g_macros.m[slot].cmds[i].type = b[at + 1];
        g_macros.m[slot].cmds[i].d1   = rd32(b + at + 2);
        g_macros.m[slot].cmds[i].d2   = b[at + 6];
        if (rd_utf16(b, len, at + 7, g_macros.m[slot].cmds[i].cmd,
                     sizeof(g_macros.m[slot].cmds[i].cmd)) < 0)
            g_macros.m[slot].cmds[i].cmd[0] = 0;
        after = skip_utf16(b, len, at + 7);
        if (after < 0)
            break;
        at = after;
    }
    g_macros.m[slot].cmd_count = i;
}

/* ---------------------------------------------------------------------- the party
 *
 * Five packets and one shape: an object id, a NAME IN THE MIDDLE, then a run of D. Same walk as
 * the clan roster and for the same reason -- there is no indexing past a string.
 *
 * TWO THINGS THAT ARE NOT OBVIOUS FROM THE BYTES.
 *
 * The list never contains the receiving player. PartySmallWindowAll writes memberCount - 1 and
 * skips the recipient, so "who is in my party" is always this list PLUS you. It also means a
 * leader object id that matches nobody here identifies YOU as the leader, which is the only
 * signal of that there is.
 *
 * A leader change is not a delta. The server sends DeleteAll and then the whole list again, so
 * clearing on 0x50 is not merely tidy -- it is what makes the rebuild land.
 */
static struct {
    unsigned int leader_obj;
    int loot;
    unsigned int count;
    struct {
        unsigned int obj;
        int level, class_id, race;
        int cur_hp, max_hp, cur_mp, max_mp, cur_cp, max_cp;
        char name[32];
        /* Filled from PartySpelled, which arrives separately from the roster -- see the note on
         * effects in shareframe.h for why they are kept apart rather than rebuilt together. */
        unsigned int effect_count;
        struct l2chill_buff effects[L2CHILL_PARTY_EFFECT_MAX];
        unsigned int effects_at;        /* GetTickCount() of the last PartySpelled (the clock the reader counts from) */
        /* WHAT THIS MEMBER IS TARGETING, from TargetSelected (0x29), for assist.
         *
         * DELIBERATELY NOT IN THE FRAME. The page never needs to know what anybody is targeting;
         * it asks to assist a member and the DLL resolves the id, exactly as it resolves a name
         * for the oust packet. Keeping it here means assist changes no struct and so no frame
         * version -- and it means a stale id cannot be drawn as though it were current.
         *
         * 0 means "we have not seen them pick anything". The packet is broadcast to KNOWN
         * players, so a member who targeted something before we could see them is invisible to us
         * until they pick again -- the same blind spot the client's own assist has, since this is
         * the packet it uses too. */
        unsigned int target_obj;
    } members[L2CHILL_PARTY_MAX];
} g_party;

static void publish_party(void)
{
    unsigned int i;

    if (!g_frame)
        return;
    g_frame->party_seq++;
    MemoryBarrier();
    g_frame->party_leader_obj = g_party.leader_obj;
    g_frame->party_loot = g_party.loot;
    for (i = 0; i < g_party.count && i < L2CHILL_PARTY_MAX; i++) {
        g_frame->party_members[i].obj      = g_party.members[i].obj;
        g_frame->party_members[i].level    = g_party.members[i].level;
        g_frame->party_members[i].class_id = g_party.members[i].class_id;
        g_frame->party_members[i].race     = g_party.members[i].race;
        g_frame->party_members[i].cur_hp   = g_party.members[i].cur_hp;
        g_frame->party_members[i].max_hp   = g_party.members[i].max_hp;
        g_frame->party_members[i].cur_mp   = g_party.members[i].cur_mp;
        g_frame->party_members[i].max_mp   = g_party.members[i].max_mp;
        g_frame->party_members[i].cur_cp   = g_party.members[i].cur_cp;
        g_frame->party_members[i].max_cp   = g_party.members[i].max_cp;
        lstrcpynA(g_frame->party_members[i].name, g_party.members[i].name,
                  sizeof(g_frame->party_members[i].name));
        {
            unsigned int e = g_party.members[i].effect_count;
            if (e > L2CHILL_PARTY_EFFECT_MAX)
                e = L2CHILL_PARTY_EFFECT_MAX;
            memcpy(g_frame->party_members[i].effects, g_party.members[i].effects,
                   e * sizeof(g_frame->party_members[i].effects[0]));
            g_frame->party_members[i].effect_count = e;
        }
        g_frame->party_members[i].target_obj = g_party.members[i].target_obj;
        g_frame->party_members[i].effects_at = g_party.members[i].effects_at;
    }
    g_frame->party_count = i;
    MemoryBarrier();
    g_frame->party_seq++;
}

/* One member's effects, out of PartySpelled. Declared far above, beside the parser that splits
 * the packet up; this half needs the roster and so lives here.
 *
 * ONLY FOR SOMEBODY ALREADY ON THE ROSTER, and deliberately not through party_slot_for -- that
 * would ALLOCATE a slot for an unknown object id, and this packet is broadcast for people we are
 * not partied with, a summon's owner most obviously. Inventing a member from it would draw a row
 * with no name and no vitals.
 *
 * The player's own effects never land here either: the roster never contains the recipient, so
 * our object id matches no slot. Ours arrive as MagicEffectIcons and parse_effect_icons has them.
 *
 * `e` points PAST the header, so the caller has already done the bounds work for it. */
static void party_spelled(unsigned int obj, const unsigned char *e, int len, unsigned int count)
{
    unsigned int i, n;
    int at = 0;

    for (i = 0; i < g_party.count; i++) {
        if (g_party.members[i].obj != obj)
            continue;
        for (n = 0; n < count && n < L2CHILL_PARTY_EFFECT_MAX; n++) {
            if (at + 10 > len)
                break;                  /* truncated: keep what parsed rather than the lot */
            g_party.members[i].effects[n].skill_id = rd32(e + at);
            g_party.members[i].effects[n].level    = (int)rd16(e + at + 4);
            g_party.members[i].effects[n].seconds  = (int)rd32(e + at + 6);
            at += 10;
        }
        g_party.members[i].effect_count = n;
        g_party.members[i].effects_at = GetTickCount();
        publish_party();
        return;
    }
}

static int party_slot_for(unsigned int obj)
{
    unsigned int i;

    for (i = 0; i < g_party.count; i++)
        if (g_party.members[i].obj == obj)
            return (int)i;
    if (g_party.count >= L2CHILL_PARTY_MAX)
        return -1;
    /* A slot handed out fresh carries whatever the last occupant left in it. Only the effects and
     * the assist target need saying so: every other field is written by the caller before it is
     * read, and these two are written by packets that may never arrive for this member. */
    g_party.members[g_party.count].effect_count = 0;
    g_party.members[g_party.count].target_obj = 0;
    return (int)g_party.count++;
}

/* TargetSelected (0x29): somebody near us picked a target. D who, D what, then their position.
 *
 * THIS IS HOW ASSIST WORKS, and it is worth saying that it is not a trick. The client's own party
 * window right-click calls a native RequestAssist, and the only way any client can know what
 * another player is aiming at is this packet -- the server broadcasts it to everyone in range
 * whenever anybody selects anything. So keeping the last one per member is precisely the state
 * the client keeps for the same button.
 *
 * FIND-ONLY, never party_slot_for: this is broadcast for every player in sight, and a lookup that
 * allocates would fill the roster with strangers who happened to walk past and click something.
 * The party's own packets are the only thing allowed to decide who is in it.
 */
static void parse_target_selected(const unsigned char *b, int len)
{
    unsigned int who, what, i;

    if (len < 13)
        return;
    who  = rd32(b + 1);
    what = rd32(b + 5);

    for (i = 0; i < g_party.count; i++) {
        if (g_party.members[i].obj == who) {
            g_party.members[i].target_obj = what;
            return;
        }
    }
}

/* The ten D that follow the name in 0x4e, and the eight that follow it in 0x52. Same order in
 * both, which is why one reader serves them: CP, HP, MP, level, class. */
static void party_vitals(const unsigned char *b, int at, int slot)
{
    g_party.members[slot].cur_cp   = (int)rd32(b + at + 0);
    g_party.members[slot].max_cp   = (int)rd32(b + at + 4);
    g_party.members[slot].cur_hp   = (int)rd32(b + at + 8);
    g_party.members[slot].max_hp   = (int)rd32(b + at + 12);
    g_party.members[slot].cur_mp   = (int)rd32(b + at + 16);
    g_party.members[slot].max_mp   = (int)rd32(b + at + 20);
    g_party.members[slot].level    = (int)rd32(b + at + 24);
    g_party.members[slot].class_id = (int)rd32(b + at + 28);
}

/* PartySmallWindowAll (0x4e): the whole party, minus the player.
 *
 * THE COUNT IN THE HEADER IS NOT THE NUMBER OF RECORDS, and trusting it cost a real bug. The
 * server writes `getMemberCount() - 1` and then loops over every member that is not the receiver,
 * which agree only when the receiver is already IN getPartyMembers(). On a JOIN they are not:
 * addPartyMember sends this packet to the new player and adds them to the list afterwards, so the
 * count is one short of the records that follow it, every time, for the person who just joined.
 *
 * What that looked like from the outside was the party window missing exactly one member on
 * joining -- and, far worse, a Kick button appearing for somebody who was not the leader. The page
 * decides "am I the leader" the only way the client can, by finding the leader's id NOT in the
 * roster, and a two-person party seen by the joiner had a count of zero, an empty roster, and
 * therefore a leader who matched nobody.
 *
 * So the records are read until the BYTES run out. Each one is self-delimiting -- an id, a string,
 * then a fixed 40 -- nothing follows them in the packet, and the array bound still stops a
 * malformed length from running anywhere. The header count is simply not consulted.
 */
static void parse_party_all(const unsigned char *b, int len)
{
    unsigned int got = 0;
    int at = 13;

    if (len < 13)
        return;

    g_party.leader_obj = rd32(b + 1);
    g_party.loot = (int)rd32(b + 5);
    g_party.count = 0;

    while (got < L2CHILL_PARTY_MAX && at + 4 < len) {
        unsigned int obj = rd32(b + at);
        char name[32];
        int after;

        if (rd_utf16(b, len, at + 4, name, sizeof(name)) < 0)
            break;
        after = skip_utf16(b, len, at + 4);
        if (after < 0 || after + 40 > len)
            break;

        g_party.members[got].obj = obj;
        lstrcpynA(g_party.members[got].name, name, sizeof(g_party.members[got].name));
        party_vitals(b, after, (int)got);
        g_party.members[got].race = (int)rd32(b + after + 36);
        /* THE EFFECTS GO WITH THE SLOT, and this is a full rebuild -- the server sends DeleteAll
         * and then this whole list again whenever the composition changes. Slot 2 belonging to
         * somebody else now means slot 2's icons belong to nobody, and leaving them would show a
         * player carrying the buffs of the person who used to sit there. PartySpelled refills
         * them within a moment for anyone actually buffed.
         *
         * The per-member UPDATE packet must not do this -- see the note in shareframe.h. That one
         * arrives every time anybody's health moves, and clearing there would blank the whole
         * party's icons several times a second. */
        g_party.members[got].effect_count = 0;
        /* Same reasoning as the effects: this slot may be a different person now, and whatever
         * the last occupant was aiming at is not an answer about this one. */
        g_party.members[got].target_obj = 0;
        got++;
        at = after + 40;
    }
    g_party.count = got;
}

/* PartySmallWindowAdd (0x4f): one member, and the header again. Its last field is a hardcoded
 * zero where 0x4e writes the race, so a member who joined is race 0 until the next full list --
 * left unset here rather than written as human. */
static void parse_party_add(const unsigned char *b, int len)
{
    unsigned int obj;
    char name[32];
    int after, slot;

    if (len < 14)
        return;
    g_party.leader_obj = rd32(b + 1);
    g_party.loot = (int)rd32(b + 5);
    obj = rd32(b + 9);
    if (!obj)
        return;
    if (rd_utf16(b, len, 13, name, sizeof(name)) < 0)
        return;
    after = skip_utf16(b, len, 13);
    if (after < 0 || after + 32 > len)
        return;

    slot = party_slot_for(obj);
    if (slot < 0)
        return;
    g_party.members[slot].obj = obj;
    lstrcpynA(g_party.members[slot].name, name, sizeof(g_party.members[slot].name));
    party_vitals(b, after, slot);
}

/* PartySmallWindowUpdate (0x52): the running values. No leader, no loot rule, no race. */
static void parse_party_update(const unsigned char *b, int len)
{
    unsigned int obj;
    char name[32];
    int after, slot;

    if (len < 6)
        return;
    obj = rd32(b + 1);
    if (!obj)
        return;
    if (rd_utf16(b, len, 5, name, sizeof(name)) < 0)
        return;
    after = skip_utf16(b, len, 5);
    if (after < 0 || after + 32 > len)
        return;

    slot = party_slot_for(obj);
    if (slot < 0)
        return;
    g_party.members[slot].obj = obj;
    lstrcpynA(g_party.members[slot].name, name, sizeof(g_party.members[slot].name));
    party_vitals(b, after, slot);
}

static void parse_party_del(const unsigned char *b, int len)
{
    unsigned int obj, i, j;

    if (len < 5)
        return;
    obj = rd32(b + 1);
    for (i = 0; i < g_party.count; i++) {
        if (g_party.members[i].obj != obj)
            continue;
        for (j = i; j + 1 < g_party.count; j++)
            g_party.members[j] = g_party.members[j + 1];
        g_party.count--;
        return;
    }
}

/* ------------------------------------------------------------------------- chat
 *
 * CreatureSay (0x4a), which has TWO SHAPES and writes no flag saying which:
 *
 *   D objectId, D textType, S charName, D npcString, S text          <- somebody spoke
 *   D objectId, D textType, D charId,   D npcString, S params...     <- a canned line
 *
 * The second exists for the boat announcements and, in this server's source, for nothing else --
 * every one of the 70-odd other call sites passes a name and a string. So the channel decides:
 * BOAT is read as the id shape and skipped, everything else as the name shape. That is a claim
 * about this server rather than about the protocol, which is why it is written down here next to
 * the code that depends on it instead of being inferred from a byte at read time. Guessing from
 * the bytes is not possible in general -- an object id is four bytes and so is a two-character
 * name -- and a wrong guess puts a length prefix into somebody's sentence.
 *
 * NOTHING IS FILTERED BY CHANNEL. A page that wants only its own tabs can have them; deciding
 * here which channels are worth keeping would mean a DLL rebuild the first time somebody wanted
 * trade chat back.
 */
static struct {
    unsigned int total;                         /* lines ever received */
    struct l2chill_chat_line ring[L2CHILL_CHAT_MAX];
} g_chat;

static void publish_chat(void)
{
    unsigned int i;

    if (!g_frame)
        return;
    g_frame->chat_seq++;
    MemoryBarrier();
    g_frame->chat_total = g_chat.total;
    for (i = 0; i < L2CHILL_CHAT_MAX; i++)
        g_frame->chat[i] = g_chat.ring[i];
    MemoryBarrier();
    g_frame->chat_seq++;
}

static void parse_creature_say(const unsigned char *b, int len)
{
    struct l2chill_chat_line *line;
    char name[L2CHILL_CHAT_NAME], text[L2CHILL_CHAT_TEXT];
    int type, at;

    if (len < 13)
        return;
    type = (int)rd32(b + 5);

    /* The id shape. Its text is a system-message id with parameters after it, which is a whole
     * string table away from being renderable here -- and it is the boat telling everybody it is
     * leaving, which no chat window has ever needed. */
    if (type == 11)
        return;

    at = rd_utf16_u8(b, len, 9, name, sizeof(name));
    if (at < 0 || at + 4 > len)
        return;
#ifndef MYTHIC_NO_CRYPT
    at += 4;                                    /* the npcString D, unused in this shape */
#else
    /* INTERLUDE: CreatureSay is D obj, D type, S name, S text -- there is NO npcString D before
     * the text (that field arrived with Gracia). Skipping it ate the first two UTF-16 characters
     * of every chat line ("eap medals" for "Cheap medals"; found 2026-09-11). */
#endif
    if (rd_utf16_u8(b, len, at, text, sizeof(text)) < 0)
        return;
    if (!text[0])
        return;                                 /* nothing said; nothing to show */

    line = &g_chat.ring[g_chat.total % L2CHILL_CHAT_MAX];
    line->id = g_chat.total + 1;
    line->type = type;
    lstrcpynA(line->name, name, sizeof(line->name));
    lstrcpynA(line->text, text, sizeof(line->text));
    g_chat.total++;
    publish_chat();
}

/* PledgeCrest (0x6c): D crestId, D size, then the file itself.
 *
 * MOVED WITHOUT BEING UNDERSTOOD, on purpose. It is a 16x16 DXT1 DDS -- 128 bytes of header and
 * sixteen 4x4 blocks -- and the page is the only side that needs to know that, because the page is
 * the only side that draws. Teaching the DLL an image format to carry an image it never looks at
 * would be work in the wrong place.
 *
 * The declared size is checked against what arrived AND against the buffer, because it is the one
 * field here that decides how much we copy. */
static void parse_pledge_crest(const unsigned char *b, int len)
{
    unsigned int id, size;

    if (len < 9 || !g_frame)
        return;
    id = rd32(b + 1);
    size = rd32(b + 5);
    if (size > L2CHILL_CREST_BYTES || (int)(9u + size) > len)
        return;

    g_frame->crest_seq++;
    MemoryBarrier();
    g_frame->crest_id = id;
    g_frame->crest_len = size;
    if (size)
        memcpy(g_frame->crest, b + 9, size);
    MemoryBarrier();
    g_frame->crest_seq++;
}

/* NpcHtmlMessage (0x0f): D npcObjectId, S html, D 0.
 *
 * The page is stored as it arrived. The server has already run encodeBypasses over it, rewriting
 * every link into a token it will accept exactly once, so anything we did to the text -- trimming,
 * normalising, "cleaning" -- would break the links inside it. The panel renders it and hands the
 * token straight back.
 *
 * Read through rd_utf16_u8 rather than rd_utf16 because these pages carry the server's own text
 * and this one is written for a Polish server; an item name losing its accents is untidy, a quest
 * losing them is unreadable.
 */
static void parse_npc_html(const unsigned char *b, int len)
{
    static char page[L2CHILL_HTML_MAX];
    int after;

    if (len < 5 || !g_frame)
        return;

    after = rd_utf16_u8(b, len, 5, page, sizeof(page));
    if (after < 0)
        return;                                 /* no terminator; not the packet we think */

    g_frame->html_seq++;
    MemoryBarrier();
    g_frame->html_obj = rd32(b + 1);
    g_frame->html_len = (unsigned int)lstrlenA(page);
    memcpy(g_frame->html, page, (size_t)g_frame->html_len + 1);
    MemoryBarrier();
    g_frame->html_seq++;
}

/* ----------------------------------------------------------- being asked
 *
 * Five packets that all mean "somebody wants something and the game is waiting for yes or no":
 * a party, a clan, an alliance, a friendship, a trade.
 *
 * THE ANSWERS WERE ALREADY REACHABLE. Accept has been in the action list for most of these since
 * the bar was built, and the missing declines were four one-line packets. What the panel could not
 * do was know it had been ASKED, which is why the client's own dialog -- one of the windows this
 * HUD is supposed to have retired -- was still the only thing on screen offering the choice.
 *
 * THE TRADE REQUEST CARRIES NO NAME, only the asker's object id, so the name is looked up in the
 * same player cache target_player_name reads. A trade request comes from somebody standing next to
 * you, which is exactly the case that cache exists for; if they are somehow not in it the dialog
 * says so rather than inventing a name, because "accept a trade with (unknown)" is a decision a
 * player can still make correctly and a made-up name is not.
 */
static const char *player_name_for(unsigned int obj)
{
    struct player_seen *pl;

    if (!obj)
        return 0;
    pl = &g_players[obj % L2_PLAYER_CACHE];
    return (pl->obj == obj && pl->name[0]) ? pl->name : 0;
}

static void publish_ask(int kind, unsigned int obj, int extra, const char *name)
{
    if (!g_frame)
        return;
    g_frame->ask_seq++;
    MemoryBarrier();
    g_frame->ask_kind = kind;
    g_frame->ask_obj = obj;
    g_frame->ask_extra = extra;
    lstrcpynA(g_frame->ask_name, name ? name : "", sizeof(g_frame->ask_name));
    MemoryBarrier();
    g_frame->ask_seq++;
}

static void parse_ask(const unsigned char *b, int len)
{
    char name[36];

    switch (b[0]) {
    case 0x39: {                                /* AskJoinParty: S name, D loot */
        /* The loot rule is worth carrying rather than dropping: "finders keepers" and "random
         * including spoil" are different parties to be in, and it is the one fact about the
         * invitation that the player cannot find out after accepting. */
        const int after = rd_utf16(b, len, 1, name, sizeof(name));
        if (after < 0)
            return;
        publish_ask(L2CHILL_ASK_PARTY, 0,
                    (after + 4 <= len) ? (int)rd32(b + after) : 0, name);
        return;
    }

    case 0x32:                                  /* AskJoinPledge: D obj, S pledge name */
        if (len < 5 || rd_utf16(b, len, 5, name, sizeof(name)) < 0)
            return;
        publish_ask(L2CHILL_ASK_CLAN, rd32(b + 1), 0, name);
        return;

    case 0xA8:                                  /* AskJoinAlly: D obj, S name */
        if (len < 5 || rd_utf16(b, len, 5, name, sizeof(name)) < 0)
            return;
        publish_ask(L2CHILL_ASK_ALLY, rd32(b + 1), 0, name);
        return;

    case 0x7D:                                  /* AskJoinFriend: S name, D 0 */
        if (rd_utf16(b, len, 1, name, sizeof(name)) < 0)
            return;
        publish_ask(L2CHILL_ASK_FRIEND, 0, 0, name);
        return;

    case 0xED: {                                /* ConfirmDlg: the generic yes/no */
        /* D messageId, then optionally D argc and that many typed arguments, then an optional
         * time and an optional requester id.
         *
         * THE TAIL IS AMBIGUOUS BY CONSTRUCTION. The server writes the time only when it is
         * non-zero and the requester only when it is non-zero, and nothing in the packet says
         * which of the trailing words is which. So the LAST full word is taken as the requester
         * id, and being wrong about it is harmless: DlgAnswer's request id is used to look up a
         * timeout, a miss finds nothing, and the answer then stands as given. Guessing costs
         * nothing here and refusing to parse would cost a resurrection.
         *
         * The first TEXT argument is kept because that is the name in "$c1 wishes to summon you"
         * and "$s1 is asking to resurrect you"; the numbers are not, because the page renders
         * these from a table keyed on the message id rather than by substitution. */
        int at2 = 5, argc2, i2, last = 0;
        char first[36];

        first[0] = 0;
        if (len < 5)
            return;
        if (at2 + 4 <= len) {
            argc2 = (int)rd32(b + at2);
            at2 += 4;
            if (argc2 < 0 || argc2 > 16)
                argc2 = 0;
            for (i2 = 0; i2 < argc2 && at2 + 4 <= len; i2++) {
                const int t2 = (int)rd32(b + at2);
                at2 += 4;
                if (t2 == L2CHILL_SYSARG_TEXT) {
                    char tmp[36];
                    const int after2 = rd_utf16(b, len, at2, tmp, sizeof(tmp));
                    if (after2 < 0)
                        break;
                    if (!first[0])
                        lstrcpynA(first, tmp, sizeof(first));
                    at2 = after2;
                } else if (t2 == L2CHILL_SYSARG_SKILL) {
                    at2 += 8;
                } else if (t2 == L2CHILL_SYSARG_ZONE) {
                    at2 += 12;
                } else {
                    at2 += 4;
                }
            }
            while (at2 + 4 <= len) {            /* the time and/or the requester */
                last = (int)rd32(b + at2);
                at2 += 4;
            }
        }
        publish_ask(L2CHILL_ASK_CONFIRM, (unsigned int)last, (int)rd32(b + 1), first);
        return;
    }

    case 0x5E: {                                /* SendTradeRequest: D obj, and nothing else */
        const unsigned int obj = (len >= 5) ? rd32(b + 1) : 0u;
        const char *who = player_name_for(obj);
        if (!obj)
            return;
        publish_ask(L2CHILL_ASK_TRADE, obj, 0, who ? who : "");
        return;
    }

    default:
        return;
    }
}

/* ------------------------------------------------------- the system messages
 *
 * SystemMessage (0x64): D messageId, D argc, then argc arguments each of D type followed by its
 * own payload -- a string, one number, two for a skill, three for a zone.
 *
 * WALKED IN FULL EVEN WHEN WE STOP STORING. The arguments are variable width, so there is no
 * skipping to the end: an unknown type is the point at which we stop trusting the offsets, and
 * the message is abandoned rather than half-read. Storing only the first three is a bound on the
 * ARRAY, not on the walk.
 *
 * The words are not here and never will be. "$c1 has given you $s2 damage" lives in the client's
 * own systemmsg-e.dat and the panel has the same tables the client does; what crosses is what the
 * packet said. See the note in shareframe.h.
 */
static struct {
    unsigned int total;
    struct l2chill_sysmsg ring[L2CHILL_SYSMSG_MAX];
} g_sys;

static void parse_system_message(const unsigned char *b, int len)
{
    struct l2chill_sysmsg m;
    int at = 9, argc, i;

    if (len < 9)
        return;

    ZeroMemory(&m, sizeof(m));
    m.msg = rd32(b + 1);
    argc = (int)rd32(b + 5);
    if (argc < 0 || argc > 16)
        return;                                 /* not an argument count; a misread */

    for (i = 0; i < argc; i++) {
        int type, keep = (i < L2CHILL_SYSMSG_ARGS);
        struct l2chill_sysmsg_arg *a = keep ? &m.args[i] : 0;

        if (at + 4 > len)
            return;
        type = (int)rd32(b + at);
        at += 4;

        switch (type) {
        case L2CHILL_SYSARG_TEXT: {
            char s[L2CHILL_SYSMSG_TEXT];
            const int after = rd_utf16_u8(b, len, at, s, sizeof(s));
            if (after < 0)
                return;
            if (a) { a->type = type; lstrcpynA(a->text, s, sizeof(a->text)); }
            at = after;
            break;
        }
        case L2CHILL_SYSARG_NUMBER:
        case L2CHILL_SYSARG_NPC:
        case L2CHILL_SYSARG_ITEM:
            if (at + 4 > len)
                return;
            if (a) { a->type = type; a->a = (int)rd32(b + at); }
            at += 4;
            break;

        case L2CHILL_SYSARG_SKILL:
            if (at + 8 > len)
                return;
            if (a) { a->type = type; a->a = (int)rd32(b + at); a->b = (int)rd32(b + at + 4); }
            at += 8;
            break;

        case L2CHILL_SYSARG_ZONE:
            if (at + 12 > len)
                return;
            if (a) { a->type = type; a->a = (int)rd32(b + at); a->b = (int)rd32(b + at + 4); }
            at += 12;
            break;

        default:
            return;                             /* the offsets are no longer what we think */
        }
    }

    m.argc = argc < L2CHILL_SYSMSG_ARGS ? argc : L2CHILL_SYSMSG_ARGS;
    m.id = g_sys.total + 1;
    g_sys.ring[g_sys.total % L2CHILL_SYSMSG_MAX] = m;
    g_sys.total++;

    /* WRITTEN STRAIGHT INTO THE FRAME, one slot, rather than through a publish that copies the
     * whole ring. These arrive on every sword swing; the host reads whatever accumulated on its
     * next pump, so the cost of a busy fight is one snapshot per pump instead of one per hit. */
    if (g_frame) {
        g_frame->sys_seq++;
        MemoryBarrier();
        g_frame->sys[(g_sys.total - 1) % L2CHILL_SYSMSG_MAX] = m;
        g_frame->sys_total = g_sys.total;
        MemoryBarrier();
        g_frame->sys_seq++;
    }
}

/* ------------------------------------------------------------------------- the clan
 *
 * PledgeShowMemberListAll (0x53) is the whole window in one packet, and the server sends it
 * unprompted at login. It is also the most string-infested packet we parse: the clan name, the
 * leader's name and the ally's name are all writeS in the middle of the header, and then EVERY
 * MEMBER RECORD begins with another one. There is no indexing into this roster -- each record
 * has to be walked to find the next.
 *
 * Two traps worth naming, because both produce a plausible wrong answer rather than a failure:
 *
 *   0x55's "online" field is the member's OBJECT ID when online and 0 when offline, despite a
 *   comment in the server saying 1/0. Read as a boolean it happens to work; read as an object id
 *   it also works. Read as a boolean and then USED as an object id, it does not.
 *
 *   The war list declares a count and then skips clans it cannot resolve, so the count can be
 *   larger than the number of records actually present. Trusting it walks off the end.
 */
static struct {
    unsigned int id;
    unsigned int crest_id;
    unsigned int ally_id;
    int level, castle, hall, rank, reputation, at_war;
    char name[32], leader[32], ally_name[32];
    unsigned int member_count, member_dropped;
    struct {
        unsigned int obj;
        int level, class_id, online, leader;
        char name[32];
    } members[L2CHILL_CLAN_MEMBER_MAX];
    unsigned int skill_count;
    struct { unsigned int id; int level; } skills[L2CHILL_CLAN_SKILL_MAX];
    unsigned int war_count;
    char wars[L2CHILL_CLAN_WAR_MAX][32];
} g_clan;

/* The one member the clan window is currently showing. See publish_clan_detail for why there is
 * one of these rather than a table. */
static struct {
    char name[32], title[32], sub[32], appr[32];
    int pledge_type, grade, privs;
} g_clan_detail = { { 0 }, { 0 }, { 0 }, { 0 }, 0, 0, -1 };

static void publish_clan(void)
{
    unsigned int i;

    if (!g_frame)
        return;
    g_frame->clan_seq++;
    MemoryBarrier();
    g_frame->clan_id         = g_clan.id;
    g_frame->clan_crest_id   = g_clan.crest_id;
    g_frame->clan_ally_id    = g_clan.ally_id;
    g_frame->clan_level      = g_clan.level;
    g_frame->clan_castle     = g_clan.castle;
    g_frame->clan_hall       = g_clan.hall;
    g_frame->clan_rank       = g_clan.rank;
    g_frame->clan_reputation = g_clan.reputation;
    g_frame->clan_at_war     = g_clan.at_war;
    lstrcpynA(g_frame->clan_name, g_clan.name, sizeof(g_frame->clan_name));
    lstrcpynA(g_frame->clan_leader, g_clan.leader, sizeof(g_frame->clan_leader));
    lstrcpynA(g_frame->clan_ally_name, g_clan.ally_name, sizeof(g_frame->clan_ally_name));
    for (i = 0; i < g_clan.member_count && i < L2CHILL_CLAN_MEMBER_MAX; i++) {
        g_frame->clan_members[i].obj      = g_clan.members[i].obj;
        g_frame->clan_members[i].level    = g_clan.members[i].level;
        g_frame->clan_members[i].class_id = g_clan.members[i].class_id;
        g_frame->clan_members[i].online   = g_clan.members[i].online;
        g_frame->clan_members[i].leader   = g_clan.members[i].leader;
        lstrcpynA(g_frame->clan_members[i].name, g_clan.members[i].name,
                  sizeof(g_frame->clan_members[i].name));
    }
    g_frame->clan_member_count = i;
    g_frame->clan_member_dropped = g_clan.member_dropped;
    for (i = 0; i < g_clan.skill_count && i < L2CHILL_CLAN_SKILL_MAX; i++) {
        g_frame->clan_skills[i].id    = g_clan.skills[i].id;
        g_frame->clan_skills[i].level = g_clan.skills[i].level;
    }
    g_frame->clan_skill_count = i;
    for (i = 0; i < g_clan.war_count && i < L2CHILL_CLAN_WAR_MAX; i++)
        lstrcpynA(g_frame->clan_wars[i], g_clan.wars[i], sizeof(g_frame->clan_wars[i]));
    g_frame->clan_war_count = i;
    MemoryBarrier();
    g_frame->clan_seq++;
}

/* Find a member by name, or the first free slot, or -1 when there is no room. */
static int clan_slot_for(const char *name)
{
    unsigned int i;

    for (i = 0; i < g_clan.member_count; i++)
        if (lstrcmpiA(g_clan.members[i].name, name) == 0)
            return (int)i;
    if (g_clan.member_count >= L2CHILL_CLAN_MEMBER_MAX)
        return -1;
    return (int)g_clan.member_count++;
}

/* PledgeShowMemberListAll (0x53): the header and the whole main-pledge roster. */
static void parse_clan_all(const unsigned char *b, int len)
{
    int at, a2;
    unsigned int want, got = 0;

    if (len < 14)
        return;

    ZeroMemory(&g_clan, sizeof(g_clan));
    g_clan.id = rd32(b + 5);

    if (rd_utf16(b, len, 13, g_clan.name, sizeof(g_clan.name)) < 0)
        g_clan.name[0] = 0;
    at = skip_utf16(b, len, 13);
    if (at < 0)
        return;
    if (rd_utf16(b, len, at, g_clan.leader, sizeof(g_clan.leader)) < 0)
        g_clan.leader[0] = 0;
    at = skip_utf16(b, len, at);
    if (at < 0 || at + 36 > len)
        return;

    g_clan.crest_id   = rd32(b + at + 0);
    g_clan.level      = (int)rd32(b + at + 4);
    g_clan.castle     = (int)rd32(b + at + 8);
    g_clan.hall       = (int)rd32(b + at + 12);
    g_clan.rank       = (int)rd32(b + at + 16);
    g_clan.reputation = (int)rd32(b + at + 20);
    g_clan.ally_id    = rd32(b + at + 32);

    if (rd_utf16(b, len, at + 36, g_clan.ally_name, sizeof(g_clan.ally_name)) < 0)
        g_clan.ally_name[0] = 0;
    a2 = skip_utf16(b, len, at + 36);
    if (a2 < 0 || a2 + 12 > len)
        return;
    g_clan.at_war = (int)rd32(b + a2 + 4);
    want = rd32(b + a2 + 8);
    at = a2 + 12;

    /* WALKED, NOT INDEXED. Every record starts with a name, so the only way to the next one is
     * through this one. Bounded by the buffer as well as by the count, because a count that
     * disagrees with the bytes must not be the thing that decides where we stop reading. */
    while (got < want && at < len) {
        char name[32];
        int after;

        if (rd_utf16(b, len, at, name, sizeof(name)) < 0)
            break;
        after = skip_utf16(b, len, at);
        if (after < 0 || after + 24 > len)
            break;

        if (got < L2CHILL_CLAN_MEMBER_MAX) {
            lstrcpynA(g_clan.members[got].name, name, sizeof(g_clan.members[got].name));
            g_clan.members[got].level    = (int)rd32(b + after + 0);
            g_clan.members[got].class_id = (int)rd32(b + after + 4);
            g_clan.members[got].obj      = rd32(b + after + 12);
            g_clan.members[got].online   = rd32(b + after + 16) ? 1 : 0;
            g_clan.members[got].leader   = rd32(b + after + 20) ? 1 : 0;
        } else {
            g_clan.member_dropped++;
        }
        got++;
        at = after + 24;
    }
    g_clan.member_count = (got < L2CHILL_CLAN_MEMBER_MAX) ? got : L2CHILL_CLAN_MEMBER_MAX;
}

/* PledgeShowMemberListAdd (0x55) and ...Update (0x54). Same first four fields; they diverge
 * after that, and 0x55's "online" is an object id where 0x54's is a real boolean. Both are
 * treated as "nonzero means online", which is true of each. */
static void parse_clan_member(const unsigned char *b, int len, int is_update)
{
    char name[32];
    int after, slot;

    if (rd_utf16(b, len, 1, name, sizeof(name)) < 0 || !name[0])
        return;
    after = skip_utf16(b, len, 1);
    if (after < 0 || after + (is_update ? 28 : 24) > len)
        return;

    slot = clan_slot_for(name);
    if (slot < 0)
        return;

    lstrcpynA(g_clan.members[slot].name, name, sizeof(g_clan.members[slot].name));
    g_clan.members[slot].level    = (int)rd32(b + after + 0);
    g_clan.members[slot].class_id = (int)rd32(b + after + 4);
    if (is_update) {
        g_clan.members[slot].obj    = rd32(b + after + 12);
        g_clan.members[slot].online = rd32(b + after + 16) ? 1 : 0;
        g_clan.members[slot].leader = rd32(b + after + 24) ? 1 : 0;
    } else {
        /* 0x55 has no object id of its own: the field at +16 IS the object id when online. */
        const unsigned int who = rd32(b + after + 16);
        g_clan.members[slot].obj    = who;
        g_clan.members[slot].online = who ? 1 : 0;
    }
}

static void parse_clan_member_del(const unsigned char *b, int len)
{
    char name[32];
    unsigned int i, j;

    if (rd_utf16(b, len, 1, name, sizeof(name)) < 0 || !name[0])
        return;
    for (i = 0; i < g_clan.member_count; i++) {
        if (lstrcmpiA(g_clan.members[i].name, name) != 0)
            continue;
        for (j = i; j + 1 < g_clan.member_count; j++)
            g_clan.members[j] = g_clan.members[j + 1];
        g_clan.member_count--;
        return;
    }
}

/* PledgeShowInfoUpdate (0x88). The header again, on reputation and castle changes. It carries no
 * clan NAME, so nothing here may overwrite one -- a window that blanked its own title every time
 * the clan gained reputation would look broken at the least convenient moment. */
static void parse_clan_info_update(const unsigned char *b, int len)
{
    int at;

    if (len < 46)
        return;
    g_clan.id         = rd32(b + 1);
    g_clan.crest_id   = rd32(b + 5);
    g_clan.level      = (int)rd32(b + 9);
    g_clan.castle     = (int)rd32(b + 13);
    g_clan.hall       = (int)rd32(b + 17);
    g_clan.rank       = (int)rd32(b + 21);
    g_clan.reputation = (int)rd32(b + 25);
    g_clan.ally_id    = rd32(b + 37);
    if (rd_utf16(b, len, 41, g_clan.ally_name, sizeof(g_clan.ally_name)) < 0)
        g_clan.ally_name[0] = 0;
    at = skip_utf16(b, len, 41);
    if (at >= 0 && at + 8 <= len)
        g_clan.at_war = (int)rd32(b + at + 4);
}

/* PledgeSkillList (0xFE 0x39): a count and then fixed 8-byte records. The only clan packet with
 * no strings in it at all. */
static void parse_clan_skills(const unsigned char *b, int len)
{
    unsigned int n, i;

    if (len < 7)
        return;
    n = rd32(b + 3);
    if (n > L2CHILL_CLAN_SKILL_MAX)
        n = L2CHILL_CLAN_SKILL_MAX;
    for (i = 0; i < n; i++) {
        if (7 + (int)(i + 1) * 8 > len)
            break;
        g_clan.skills[i].id    = rd32(b + 7 + i * 8);
        g_clan.skills[i].level = (int)rd32(b + 11 + i * 8);
    }
    g_clan.skill_count = i;
}

/* THE THREE PACKETS THAT ANSWER A QUESTION ABOUT ONE MEMBER, and the rank table beside them.
 *
 * These fill the four fields the clan window has been admitting it did not have -- title, rank,
 * sub-pledge and apprentice -- and they arrive only when asked. PledgeShowMemberListAll carries
 * none of them, which was true and was read as "unreachable"; the game's own Member Info panel
 * asks per member and this is the same request.
 *
 * THE NAME IS STORED WITH THE ANSWER on purpose. Two of these are replies to a question about a
 * particular member and the player can click somebody else while one is in flight. Without the
 * name there is no way to tell a fresh answer from a stale one, and the stale one would be drawn
 * under the wrong person -- confidently, and wrongly, which is the failure mode this whole file
 * keeps guarding against.
 */
static void publish_clan_detail(void)
{
    if (!g_frame)
        return;
    g_frame->clan_detail_seq++;
    MemoryBarrier();
    lstrcpynA(g_frame->clan_detail_name,  g_clan_detail.name,  sizeof(g_frame->clan_detail_name));
    lstrcpynA(g_frame->clan_detail_title, g_clan_detail.title, sizeof(g_frame->clan_detail_title));
    lstrcpynA(g_frame->clan_detail_sub,   g_clan_detail.sub,   sizeof(g_frame->clan_detail_sub));
    lstrcpynA(g_frame->clan_detail_appr,  g_clan_detail.appr,  sizeof(g_frame->clan_detail_appr));
    g_frame->clan_detail_pledge_type = g_clan_detail.pledge_type;
    g_frame->clan_detail_grade       = g_clan_detail.grade;
    g_frame->clan_detail_privs       = g_clan_detail.privs;
    MemoryBarrier();
    g_frame->clan_detail_seq++;
}

/* PledgeReceiveMemberInfo (0xFE 0x3D): D pledgeType, S name, S title, D powerGrade,
 * S sub-pledge or clan name, S apprentice or sponsor. */
static void parse_clan_member_info(const unsigned char *b, int len)
{
    char name[32], title[32], sub[32], appr[32];
    int at, type, grade;

    if (len < 7)
        return;
    type = (int)rd32(b + 3);
    at = rd_utf16(b, len, 7, name, sizeof(name));
    if (at < 0)
        return;
    at = rd_utf16(b, len, at, title, sizeof(title));
    if (at < 0 || at + 4 > len)
        return;
    grade = (int)rd32(b + at);
    at += 4;
    at = rd_utf16(b, len, at, sub, sizeof(sub));
    if (at < 0)
        return;
    if (rd_utf16(b, len, at, appr, sizeof(appr)) < 0)
        return;

    /* A DIFFERENT MEMBER than the one we last heard about clears the privileges rather than
     * keeping them. They belong to a grade, the grade belongs to a person, and carrying the last
     * person's rights onto this one is the exact wrong answer for the one field a leader would
     * act on. -1 says "not asked yet", which the page draws as unknown rather than as none. */
    if (lstrcmpiA(g_clan_detail.name, name) != 0)
        g_clan_detail.privs = -1;

    lstrcpynA(g_clan_detail.name, name, sizeof(g_clan_detail.name));
    lstrcpynA(g_clan_detail.title, title, sizeof(g_clan_detail.title));
    lstrcpynA(g_clan_detail.sub, sub, sizeof(g_clan_detail.sub));
    lstrcpynA(g_clan_detail.appr, appr, sizeof(g_clan_detail.appr));
    g_clan_detail.pledge_type = type;
    g_clan_detail.grade = grade;
    publish_clan_detail();
}

/* PledgeReceivePowerInfo (0xFE 0x3C): D powerGrade, S name, D privileges. */
static void parse_clan_power_info(const unsigned char *b, int len)
{
    char name[32];
    int at, grade;

    if (len < 7)
        return;
    grade = (int)rd32(b + 3);
    at = rd_utf16(b, len, 7, name, sizeof(name));
    if (at < 0 || at + 4 > len)
        return;

    /* Only if it is about the member we are showing. This is a reply, the player may have moved
     * on, and privileges drawn under the wrong name is worse than none drawn at all. */
    if (lstrcmpiA(g_clan_detail.name, name) != 0)
        return;

    g_clan_detail.grade = grade;
    g_clan_detail.privs = (int)rd32(b + at);
    publish_clan_detail();
}

/* PledgePowerGradeList (0xFE 0x3B): D count, then per grade D rank, D how many hold it. */
static void parse_clan_grades(const unsigned char *b, int len)
{
    unsigned int want, i = 0;
    int at = 7;

    if (len < 7 || !g_frame)
        return;
    want = rd32(b + 3);
    if (want > 64u)
        return;

    g_frame->clan_grade_seq++;
    MemoryBarrier();
    while (i < 9u && i < want && at + 8 <= len) {
        g_frame->clan_grades[i].rank    = (int)rd32(b + at);
        g_frame->clan_grades[i].members = (int)rd32(b + at + 4);
        at += 8;
        i++;
    }
    g_frame->clan_grade_count = i;
    MemoryBarrier();
    g_frame->clan_grade_seq++;
}

/* THE GRADE THE PANEL LAST ASKED ABOUT. Written where the question is sent, read where the
 * answer arrives, because ManagePledgePower does not carry it. */
static int g_rank_asked;

/* ManagePledgePower (0x30): C opcode, D 0, D 0, D privileges.
 *
 * TWO ZEROES AND A MASK. The packet carries no rank, no name and nothing else to match it
 * against -- writeImpl really is that -- so the grade it answers about is the one we last asked
 * for, kept in g_rank_asked when the question went out. The page is given both and can drop an
 * answer to a question it has moved on from.
 *
 * Sent ONLY in reply to action 1, so an unsolicited one cannot arrive and there is nothing to
 * guard against beyond the length. */
static void parse_rank_privs(const unsigned char *b, int len)
{
    if (len < 13 || !g_frame)
        return;

    g_frame->rank_privs_seq++;
    MemoryBarrier();
    g_frame->rank_privs_of = g_rank_asked;
    g_frame->rank_privs    = (int)rd32(b + 9);
    MemoryBarrier();
    g_frame->rank_privs_seq++;
    log_line("clan: grade %d may do %u", g_rank_asked, rd32(b + 9));
}

/* PledgeReceiveWarList (0xFE 0x3E). The declared count is an upper bound and nothing more: the
 * server skips clans it cannot resolve after writing it, so the records can run out early. */
static void parse_clan_wars(const unsigned char *b, int len)
{
    unsigned int i = 0;
    int at = 15;

    if (len < 15)
        return;
    while (i < L2CHILL_CLAN_WAR_MAX && at < len) {
        int after;
        if (rd_utf16(b, len, at, g_clan.wars[i], sizeof(g_clan.wars[i])) < 0)
            break;
        after = skip_utf16(b, len, at);
        if (after < 0 || after + 8 > len)
            break;
        if (g_clan.wars[i][0])
            i++;
        at = after + 8;
    }
    g_clan.war_count = i;
}

/* Every other player that comes into view. Same field positions as UserInfo, which is not a
 * coincidence -- CharInfo describes somebody else's character with the same leading block. */
static void parse_char_info(const unsigned char *b, int len)
{
    struct player_seen *slot;
    unsigned int obj;
    char name[32];

    if (len < 24)
        return;
    obj = rd32(b + 17);
    if (!obj)
        return;
    if (rd_utf16(b, len, 21, name, sizeof(name)) < 0 || !name[0])
        return;                        /* not a name where one should be; store nothing */

    slot = &g_players[obj % L2_PLAYER_CACHE];
    slot->obj = obj;
    slot->x = (int)rd32(b + 1);
    slot->y = (int)rd32(b + 5);
    slot->z = (int)rd32(b + 9);
    lstrcpynA(slot->name, name, sizeof(slot->name));
}

/* Every NPC that comes into view. Cached, not acted on -- see the note above about order. */
static void parse_npc_info(const unsigned char *b, int len)
{
    /* Fixed prefix, all of it: 1 opcode + objectId + templateId + isAttackable, then 15 D
     * (x, y, z, heading, a pad the server writes as zero, the two attack speeds, and eight
     * movement speeds), then 4 F -- and those are EIGHT bytes each, because writeF is a double.
     * Then 3 D (right hand, chest, left hand) and 5 C flags. Sums to 122; test-packets.c
     * builds the packet from NpcInfo.java and checks that it does. */
    const int NAME_AT = 1 + 4 + 4 + 4 + 15 * 4 + 4 * 8 + 3 * 4 + 5;
    struct npc_seen *slot;
    unsigned int obj, tid;
    char name[32], title[32];
    int after;

    if (len <= NAME_AT)
        return;
    obj = rd32(b + 1);
    if (!obj)
        return;

    after = rd_utf16(b, len, NAME_AT, name, sizeof(name));
    if (after < 0)
        return;

    /* Most monsters have no server-side name: the client resolves those from its own
     * npcname-e.dat by template id, which is a file we do not read. What the server DOES fill
     * in for them is the title -- "Lv 24*" when SHOW_NPC_LVL is on -- so that is the fallback.
     * A frame with a level and an HP bar and no name is still a useful frame. */
    if (!name[0] && rd_utf16(b, len, after, title, sizeof(title)) >= 0)
        lstrcpynA(name, title, sizeof(name));

    slot = &g_npc_cache[obj % L2_NPC_CACHE];
    slot->obj = obj;
    slot->hostile = (int)rd32(b + 9);
    /* x, y, z at 13, 17, 21 -- the three D immediately after isAttackable, which this parser
     * always stepped over on its way to the name. NpcInfo offset 120 is isAlikeDead, so a
     * monster that came into view already dead is not offered as something to attack. */
    slot->x = (int)rd32(b + 13);
    slot->y = (int)rd32(b + 17);
    slot->z = (int)rd32(b + 21);
    /* isAlikeDead at 120. STICKY sweepable: a spoiled corpse is marked dead==2 by the Die handler;
     * MythicLand re-broadcasts NpcInfo for the corpse, and a plain `dead = b[120] ? 1 : 0` would
     * clobber that 2 back to 1 and the bot would never sweep. Keep 2 while it stays dead; only a live
     * NpcInfo (isAlikeDead 0 -> respawn reusing the obj) resets it. */
    if (b[120]) {
        if (slot->dead == 2)                     /* DIAG: prove NpcInfo was clobbering the sweepable mark */
            log_line("NPCINFO kept sweepable obj %u", obj);
        else
            slot->dead = 1;                      /* dead, but keep an existing sweepable(2) mark */
    } else {
        slot->dead = 0;                          /* alive */
    }
    lstrcpynA(slot->name, name, sizeof(slot->name));

    /* The template id, biased by 1000000 on the wire. It is the key into npcname-e.dat, which
     * is where the name of everything the server does NOT override lives -- which is nearly
     * everything. Guarded rather than subtracted blindly: a value below the bias means this is
     * not the field we think it is, and a wrong id would name the monster as a different one. */
    tid = rd32(b + 5);
    slot->npc_id = (tid >= 1000000u) ? tid - 1000000u : 0u;

    /* Targeted already, and it just moved or changed: keep the frame current. */
    if (obj == g_target.obj) {
        g_target.hostile = slot->hostile;
        g_target.npc_id = slot->npc_id;
        lstrcpynA(g_target.name, slot->name, sizeof(g_target.name));
        publish_target();
    }
}

static void parse_my_target_selected(const unsigned char *b, int len)
{
    const struct npc_seen *slot;
    unsigned int obj;
    int diff;

    if (len < 7)
        return;
    obj = rd32(b + 1);
    if (!obj)
        return;

    ZeroMemory(&g_target, sizeof(g_target));
    g_target.obj = obj;

    /* YOURSELF. Clicking your own vitals card targets you, and the frame came up blank: NpcInfo
     * is only ever sent for npcs and summons, so the cache has nothing for a player and there is
     * no template id to look up either. We already know everything about this one -- it is the
     * character whose HP we have been drawing all along. */
    if (g_vitals.have && obj == g_vitals.obj_id) {
        lstrcpynA(g_target.name, g_vitals.name, sizeof(g_target.name));
        g_target.level = g_vitals.level;
        g_target.cur_hp = g_vitals.cur_hp;
        g_target.max_hp = g_vitals.max_hp;
        g_target.hostile = 0;
        publish_target();
        log_line("target: self (%s)", g_vitals.name);
        return;
    }

    slot = &g_npc_cache[obj % L2_NPC_CACHE];
    if (slot->obj == obj) {
        g_target.hostile = slot->hostile;
        g_target.npc_id = slot->npc_id;
        lstrcpynA(g_target.name, slot->name, sizeof(g_target.name));
    }

    /* The colour is a SIGNED short: positive when the target is below us. Sign-extended by
     * hand because the packet is bytes, not an int16_t we may alias. */
    diff = (int)(b[5] | (b[6] << 8));
    if (diff & 0x8000)
        diff -= 0x10000;

    /* Zero is ambiguous on its own -- the server sends a real difference for anything
     * attackable and a flat 0 for everything else, so "same level as me" and "no level to
     * report" arrive identically. NpcInfo breaks the tie: if it told us this thing is
     * attackable, a zero is a genuine difference and the target really is our level. Without
     * this the frame went blank whenever you targeted something exactly your own level, which
     * is most of what anyone fights. */
    /* A NON-ZERO difference proves it is attackable, whatever the cache knows: the server sends
     * a real difference only for something you can attack and a flat 0 for everything else. So
     * this settles hostility on its own, and a cache miss can no longer paint a monster green.
     * The converse does not hold -- 0 means "not attackable" OR "exactly my level" -- which is
     * why NpcInfo's answer is still used when we have it. */
    if (diff != 0)
        g_target.hostile = 1;

    if (g_vitals.have && (diff != 0 || g_target.hostile))
        g_target.level = g_vitals.level - diff;

    /* HP is deliberately left at zero: the StatusUpdate the server sends immediately after this
     * fills it, and guessing in the meantime would draw a full bar for a monster at 10%. */
    publish_target();
    log_line("target: obj %u, npc %u, level %d, %s\"%s\"", obj, g_target.npc_id,
             g_target.level, g_target.hostile ? "hostile " : "", g_target.name);
}

/* TargetUnselected (0x2a): somebody stopped targeting whatever they were targeting.
 *
 * WHOSE ID THIS IS was got backwards here, and reading the Java for assist is what found it. The
 * field is called _targetObjId, which is exactly what it sounds like and exactly what it is not:
 * the packet is built as `new TargetUnselected(this)` from the player who DESELECTED, so it
 * carries the actor's id, never the thing they let go of.
 *
 * The old line compared it against g_target.obj -- our current target -- which is wrong in both
 * directions at once. Our own deselect arrives carrying OUR id, matches nothing, and left the
 * target frame showing somebody we were no longer targeting; while a player we happened to be
 * targeting deselecting something of their own DID match, and blanked the frame for no reason.
 * broadcastPacket sends to self for a player, which is what makes the first half reachable.
 */
static void parse_target_unselected(const unsigned char *b, int len)
{
    unsigned int who, i;

    if (len < 5)
        return;
    who = rd32(b + 1);

    if (g_vitals.have && who == g_vitals.obj_id)
        forget_target();

    /* And a party member letting go means assist has nothing to aim at until they pick again.
     * Stale is worse than empty here: it would send the player at whatever that member was
     * fighting a minute ago. */
    for (i = 0; i < g_party.count; i++) {
        if (g_party.members[i].obj == who) {
            g_party.members[i].target_obj = 0;
            break;
        }
    }
}

static void parse_status_update(const unsigned char *b, int len)
{
    unsigned int obj, count, i;
    int mine, theirs;

    if (len < 9)
        return;
    obj = rd32(b + 1);
    mine   = (g_vitals.have && obj == g_vitals.obj_id);
    theirs = (g_target.obj && obj == g_target.obj);
    if (!mine && !theirs)
        return;                           /* somebody else's HP, and there are a lot of those */

    count = rd32(b + 5);
    if (count > 64u || (int)(9 + count * 8) > len)
        return;
    for (i = 0; i < count; i++) {
        const unsigned int id = rd32(b + 9 + i * 8);
        const int value = (int)rd32(b + 13 + i * 8);
        if (mine) {
            switch (id) {
            case L2_SU_LEVEL:  g_vitals.level  = value; break;
            case L2_SU_CUR_HP: g_vitals.cur_hp = value; break;
            case L2_SU_MAX_HP: g_vitals.max_hp = value; break;
            case L2_SU_CUR_MP: g_vitals.cur_mp = value; break;
            case L2_SU_MAX_MP: g_vitals.max_mp = value; break;
            case L2_SU_CUR_CP: g_vitals.cur_cp = value; break;
            case L2_SU_MAX_CP: g_vitals.max_cp = value; break;
            /* StatusUpdate carries exp as a 32-BIT field even though the character's total is
             * 64-bit, so past roughly four billion -- the top of level 80 -- it is truncated by
             * the server before we ever see it. Taken unsigned, which is right for every level
             * a player is actually gaining exp at. UserInfo remains the authority and resends
             * the full value on entering the world and on level up. */
            case L2_SU_EXP:
                g_vitals.exp_lo = (unsigned int)value;
                g_vitals.exp_hi = 0;
                break;
            default: break;
            }
        }
        /* Not "else": targeting yourself is legal and makes both true at once. */
        if (theirs) {
            switch (id) {
            case L2_SU_LEVEL:  g_target.level  = value; break;
            case L2_SU_CUR_HP: g_target.cur_hp = value; break;
            case L2_SU_MAX_HP: g_target.max_hp = value; break;
            default: break;
            }
        }
    }
    if (mine)
        publish_vitals("StatusUpdate");
    if (theirs)
        publish_target();
}

/* ------------------------------------------------------------------- buffs
 *
 * MagicEffectIcons (0x7f), and it is the simplest packet the panel reads:
 *
 *     writeH(count), then per effect: writeD(skillId), writeH(level), writeD(seconds)
 *
 * Ten bytes each, no strings, nothing variable. The duration is already in SECONDS -- the
 * server divides by 1000 on the way out -- and -1 means it does not expire.
 *
 * The whole list arrives every time, so there is nothing to merge: the previous contents are
 * replaced. A buff that ran out is simply absent from the next packet, which is why ageing
 * entries locally would be work done to arrive at a worse answer.
 *
 * These are only ever OUR buffs. Other people's effects travel in PartySpelled (0xee), a
 * different packet with a different shape and an object id in front of it.
 */
static void parse_effect_icons(const unsigned char *b, int len)
{
    static unsigned int last_count = 0xFFFFFFFFu;
    unsigned int count, i, n = 0;

    if (len < 3 || !g_frame)
        return;
    count = (unsigned int)b[1] | ((unsigned int)b[2] << 8);
    /* The declared count has to fit in the packet actually received. A short read here would
     * publish whatever followed the buffer as skill ids. */
    if ((int)(3 + count * 10) > len)
        return;

    g_frame->buffs_seq++;                     /* odd: a write is in progress */
    MemoryBarrier();
    for (i = 0; i < count && n < L2CHILL_BUFF_MAX; i++) {
        const unsigned char *e = b + 3 + i * 10;
        g_frame->buffs[n].skill_id = rd32(e);
        g_frame->buffs[n].level    = (int)((unsigned int)e[4] | ((unsigned int)e[5] << 8));
        g_frame->buffs[n].seconds  = (int)rd32(e + 6);
        n++;
    }
    g_frame->buff_count = n;
    MemoryBarrier();
    g_frame->buffs_seq++;                     /* even: consistent again */

    /* Logged on a CHANGE OF COUNT only. This packet is resent whenever any one of thirty buffs
     * ticks, and logging each would drown the file every other diagnosis is read from. */
    if (n != last_count) {
        last_count = n;
        log_line("buffs: %u active", n);
    }
}

/* ------------------------------------------------------------------ skills
 *
 * SkillList (0x58): writeD(count), then thirteen bytes each --
 *
 *     writeD(passive), writeD(level), writeD(id), writeC(disabled)
 *
 * Note the ORDER. The flag comes first and the id last, which is the opposite of what the field
 * names would lead anyone to assume, and reading it the intuitive way yields a list of skills
 * whose ids are all 0 or 1 and whose levels are plausible -- wrong in a way that looks like a
 * lookup failure rather than a parse failure.
 *
 * What the packet does NOT carry is what a skill costs or how long it takes to cast, and the
 * Skills window shows both. Those come from the server's own skill XMLs, generated into
 * skilldata.js by client/tools/l2skilldata.py, and looked up by the page.
 */
static void parse_skill_list(const unsigned char *b, int len)
{
    static unsigned int last_count = 0xFFFFFFFFu;
    unsigned int count, i, n = 0;

    if (len < 5 || !g_frame)
        return;
    count = rd32(b + 1);
    if (len < 5 || count > (unsigned int)(len - 5) / 13)
        return;                               /* the declared count does not fit what arrived
                                               * (compared by division: count * 13 overflowed) */

    g_frame->skills_seq++;                    /* odd: a write is in progress */
    MemoryBarrier();
    for (i = 0; i < count && n < L2CHILL_SKILL_MAX; i++) {
        const unsigned char *e = b + 5 + i * 13;
        g_frame->skills[n].passive  = (int)rd32(e);
        g_frame->skills[n].level    = (int)rd32(e + 4);
        g_frame->skills[n].id       = rd32(e + 8);
        g_frame->skills[n].disabled = e[12];
        n++;
    }
    g_frame->skill_count = n;
    MemoryBarrier();
    g_frame->skills_seq++;                    /* even: consistent again */

    if (n != last_count) {
        last_count = n;
        log_line("skills: %u known", n);
    }
}

/* MagicSkillUser (0x48): who cast what, and how long until they can do it again.
 *
 *     D charObjId, D targetId, D skillId, D skillLevel, D hitTime, D reuseDelay, ...
 *
 * Broadcast for everyone in range, so it is only ours when the caster is. Two uses: the action
 * bar's cooldown comes from the reuseDelay the server states for the cast that actually
 * happened, and a cast bar for other players falls out of the same packet later.
 *
 * Note the direction. Client 0x48 is ValidatePosition and server 0x48 is this -- the same
 * number means different things each way, which is ordinary in this protocol and worth saying
 * where someone might otherwise match on the number alone. */
static void parse_magic_skill_use(const unsigned char *b, int len)
{
    if (len < 25 || !g_vitals.have || !g_frame)
        return;
    if (rd32(b + 1) != g_vitals.obj_id) {
        record_aggro(rd32(b + 1), rd32(b + 5), rd32(b + 9));   /* a mob casting AT us / the summon:
                                                                 * aggro, and the SKILL (Cancel!) */
        return;                           /* somebody else casting, and most of them are */
    }

    /* A SEQLOCK now: odd while the three fields change, even (+2 in all) when done. A reader that
     * sees the same even value before and after its copy has a consistent triple; it used to be able
     * to pair a new skill id with the previous reuse under an unchanged counter. */
    g_frame->cast_seq++;                  /* odd: writing */
    MemoryBarrier();
    g_frame->cast_skill = rd32(b + 9);    /* skillId (b+13 = skillLevel, skipped) */
    g_frame->cast_time  = rd32(b + 17);   /* hitTime (ms): how long THIS cast takes to finish */
    g_frame->cast_reuse = rd32(b + 21);   /* reuseDelay (ms) */
    MemoryBarrier();                      /* all in place before the counter exposes them */
    g_frame->cast_seq++;                  /* even: done */
}

/* ---------------------------------------------------------------- inventory
 *
 * ItemList (0x1b) is the whole bag; InventoryUpdate (0x27) is what changed. Both describe an
 * item with the SAME 36 bytes, and the update simply puts a two-byte "change" in front of each
 * -- so one reader serves both and the two cannot drift apart when a field is added.
 *
 *     H type1, D objectId, D itemId, D count, H type2, H customType1,
 *     H equipped, D bodyPart, H enchant, H customType2, D augmentation, D mana
 *
 * The update is INCREMENTAL and has to be applied rather than replacing: 1 added, 2 modified,
 * 3 removed. Treating it as a snapshot would empty the bag every time one item changed, which
 * is what happens on every pick-up.
 */
static struct {
    unsigned int obj_id, item_id, body_part;
    int count, enchant, equipped, mana;
} g_items[L2CHILL_ITEM_MAX];
static unsigned int g_item_dropped;

static void publish_items(void)
{
    unsigned int i;

    if (!g_frame)
        return;
    g_frame->items_seq++;                 /* odd: a write is in progress */
    MemoryBarrier();
    for (i = 0; i < g_item_count; i++) {
        g_frame->items[i].obj_id    = g_items[i].obj_id;
        g_frame->items[i].item_id   = g_items[i].item_id;
        g_frame->items[i].count     = g_items[i].count;
        g_frame->items[i].enchant   = g_items[i].enchant;
        g_frame->items[i].equipped  = g_items[i].equipped;
        g_frame->items[i].body_part = g_items[i].body_part;
        g_frame->items[i].mana      = g_items[i].mana;
    }
    g_frame->item_count = g_item_count;
    g_frame->item_dropped = g_item_dropped;
    MemoryBarrier();
    g_frame->items_seq++;                 /* even: consistent again */
}

/* One item's 36 bytes into a slot. */
static void read_item(const unsigned char *e, unsigned int at)
{
    g_items[at].obj_id    = rd32(e + 2);
    g_items[at].item_id   = rd32(e + 6);
    g_items[at].count     = (int)rd32(e + 10);
    g_items[at].equipped  = (int)((unsigned int)e[18] | ((unsigned int)e[19] << 8));
    g_items[at].body_part = rd32(e + 20);
    g_items[at].enchant   = (int)((unsigned int)e[24] | ((unsigned int)e[25] << 8));
    /* The last four of the 36: minutes of life left on a shadow or time-limited item, and -1
     * on everything else. Read as SIGNED, because -1 is the ordinary case and 4294967295 shown
     * as a countdown would be worse than showing nothing. */
    g_items[at].mana      = (int)rd32(e + 32);
}

/* An item id from a bar slot to an object id UseItem can carry, out of the bag we already
 * track. 0 when the player is not carrying one.
 *
 * AN UNEQUIPPED ONE WINS where there is a choice. With two of the same sword, one worn, the
 * key means "put the other one on" far more often than "take this one off" -- and taking it off
 * is what clicking the worn item in the panel already does. The page applies the same rule for
 * a slot clicked with the mouse, so the two paths cannot disagree about which sword.
 */
static unsigned int find_item_object(unsigned int item_id)
{
    unsigned int i, worn = 0;

    for (i = 0; i < g_item_count; i++) {
        if (g_items[i].item_id != item_id)
            continue;
        if (!g_items[i].equipped)
            return g_items[i].obj_id;
        if (!worn)
            worn = g_items[i].obj_id;
    }
    return worn;
}

static void parse_item_list(const unsigned char *b, int len)
{
    unsigned int count, i, n = 0;

    if (len < 5)
        return;
    count = (unsigned int)b[3] | ((unsigned int)b[4] << 8);
    if ((int)(5 + count * 36) > len)
        return;                           /* the declared count does not fit what arrived */

    for (i = 0; i < count; i++) {
        if (n >= L2CHILL_ITEM_MAX)
            break;
        read_item(b + 5 + i * 36, n);
        n++;
    }
    g_item_count = n;
    g_item_dropped = (count > n) ? (count - n) : 0;
    publish_items();
    log_line("inventory: %u items%s", n,
             g_item_dropped ? " (more than we hold; the tail was dropped)" : "");
    {   /* DIAGNOSTIC: sample the parse so a wrong record stride (garbage item ids) is obvious. */
        unsigned int j, shown = n < 4 ? n : 4;
        for (j = 0; j < shown; j++)
            log_line("  inv[%u]: item_id=%u obj=%u count=%d", j,
                     g_items[j].item_id, g_items[j].obj_id, g_items[j].count);
    }
}

static void parse_inventory_update(const unsigned char *b, int len)
{
    unsigned int count, i, j;

    if (len < 3)
        return;
    count = (unsigned int)b[1] | ((unsigned int)b[2] << 8);
    if ((int)(3 + count * 38) > len)
        return;

    for (i = 0; i < count; i++) {
        const unsigned char *e = b + 3 + i * 38;
        const unsigned int change = (unsigned int)e[0] | ((unsigned int)e[1] << 8);
        const unsigned int obj = rd32(e + 4);        /* +2 for the change, then the body */
        unsigned int at = L2CHILL_ITEM_MAX;

        for (j = 0; j < g_item_count; j++) {
            if (g_items[j].obj_id == obj) { at = j; break; }
        }

        if (change == 3) {                            /* removed */
            if (at < g_item_count) {
                for (j = at; j + 1 < g_item_count; j++)
                    g_items[j] = g_items[j + 1];
                g_item_count--;
            }
            continue;
        }

        if (at == L2CHILL_ITEM_MAX) {                 /* added */
            if (g_item_count >= L2CHILL_ITEM_MAX)
                continue;
            at = g_item_count++;
        }
        read_item(e + 2, at);
    }
    publish_items();
}

/* ---------------------------------------------------- commands from the panel
 *
 * The panel asks; the client acts by TYPING. Nothing here builds a packet, and nothing here
 * ever will: GameCrypt advances its key by packet size in both directions, so one injected
 * packet moves the server's counter, leaves the client's behind, and every packet after that
 * decrypts to noise. The connection would not degrade, it would die.
 *
 * SendInput rather than PostMessage, because this client does not read input from one place.
 * It takes the mouse through DirectInput, which sits below the message queue entirely -- a
 * posted message would be invisible to it. SendInput enters at the OS level, so DirectInput,
 * GetKeyState and the window queue all see exactly what they would see from the keyboard.
 */
/* Half a keypress each. synth_vk sends down and up together, which is right for a key that acts
 * on its own and wrong for a MODIFIER, which has to stay held while the next key arrives. */
static void synth_key_down(WORD vk)
{
    INPUT in;

    ZeroMemory(&in, sizeof(in));
    in.type = INPUT_KEYBOARD;
    in.ki.wVk = vk;
    SendInput(1, &in, sizeof(INPUT));
}

static void synth_key_up(WORD vk)
{
    INPUT in;

    ZeroMemory(&in, sizeof(in));
    in.type = INPUT_KEYBOARD;
    in.ki.wVk = vk;
    in.ki.dwFlags = KEYEVENTF_KEYUP;
    SendInput(1, &in, sizeof(INPUT));
}

static void synth_vk(WORD vk)
{
    INPUT in[2];

    ZeroMemory(in, sizeof(in));
    in[0].type = INPUT_KEYBOARD;
    in[0].ki.wVk = vk;
    in[1] = in[0];
    in[1].ki.dwFlags = KEYEVENTF_KEYUP;
    SendInput(2, in, sizeof(INPUT));
}

static void synth_char(wchar_t ch)
{
    INPUT in[2];

    ZeroMemory(in, sizeof(in));
    in[0].type = INPUT_KEYBOARD;
    in[0].ki.wScan = (WORD)ch;
    in[0].ki.dwFlags = KEYEVENTF_UNICODE;      /* by character, so no keyboard layout to guess */
    in[1] = in[0];
    in[1].ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP;
    SendInput(2, in, sizeof(INPUT));
}

/* "/target <name>" typed into chat.
 *
 * The client has no key to bind for targeting yourself, so this is the input a player would
 * actually use. The name comes from UserInfo, which means we are typing the character's own
 * name rather than anything the page supplied -- the panel chose the ACTION, not the argument.
 */
/* Open a chat line we can be sure is EMPTY.
 *
 * Escape first when the player is mid-sentence: it closes the line and discards what they had
 * typed, which is a real cost and the smaller one -- the alternative is sending their unfinished
 * message to whoever was listening. Escape is only sent when we believe the line is open, so a
 * closed line never sees it and the player never loses their target to us.
 *
 * Returns with the line open and empty, whichever state we started in. */
/* Leave the chat line open and EMPTY, whichever state it started in.
 *
 * The first version pressed Escape when it believed the line was open, on the assumption that
 * Escape discards it. It does not -- the line survives, our Return then SENDS it, and the
 * player's half-typed message goes out to whoever was listening while the command that was
 * meant to run never does. Reported from the game, and the log had been reporting success the
 * whole time because it recorded what we pressed rather than what happened.
 *
 * Backspace is what actually empties it, and it needs no assumption about a key we cannot
 * observe: eighty of them clear anything a player could have typed, and on a CLOSED line they
 * do nothing at all. Then the two cases diverge in the one way that matters -- a closed line
 * needs Return to open it, an open one is already open and a Return would send it. */
/* Enough backspaces to empty anything a player could have typed into the line. The cost of
 * each is a keystroke in the budget above, so this is not free -- but leaving residue is worse
 * than paying for it: our command would append to their half-sentence and the whole thing would
 * go out as chat. */
#define L2_CHAT_CLEAR 80

static void open_chat_line(void)
{
    int i;

    if (g_chat_open) {
        for (i = 0; i < L2_CHAT_CLEAR; i++)
            synth_vk(VK_BACK);
        return;                       /* already open, and now empty */
    }
    synth_vk(VK_RETURN);
}

static void do_target_self(void)
{
    static const wchar_t prefix[] = L"/target ";
    int i;

    if (!g_vitals.have || !g_vitals.name[0]) {
        log_line("target self asked for before the character is known");
        return;
    }

    /* Set BEFORE the first key and then left to expire. Clearing it right after the last
     * SendInput was the bug: the events are queued, the game reads them frames later, and by
     * then the masks were live again and ate the very keys we had produced. */
    /* Counted before anything is pressed: the clear, the prefix, the name and the Return. */
    begin_synthesis((g_chat_open ? L2_CHAT_CLEAR : 1) + 8 + lstrlenA(g_vitals.name) + 1);
    open_chat_line();
    for (i = 0; prefix[i]; i++)
        synth_char(prefix[i]);
    for (i = 0; g_vitals.name[i]; i++)
        synth_char((wchar_t)(unsigned char)g_vitals.name[i]);
    synth_vk(VK_RETURN);                        /* send it, which also closes the line */
    g_chat_open = 0;

    log_line("target self: typed /target %s", g_vitals.name);
}

/* "/useskill <name>", which is how a player casts from the chat line and therefore how we do.
 *
 * The name is CHECKED AGAIN here even though the host already checked it. It arrives across
 * shared memory from another process and is about to be typed into the game as the player, so
 * the cost of a second pass is a loop over at most 48 bytes and the thing it prevents is our
 * own code typing a stray '/' or a newline into their chat.
 *
 * Nothing about the SKILL is verified -- whether they own it, whether it is on cooldown, or
 * whether it will work. The game answers all of that far better than we could, and typing a
 * command a player could have typed themselves is exactly the intended blast radius. */
/* Type one of the SERVER's own commands -- ".tp", ".sellbuffs" -- into the chat line.
 *
 * The same synthesis do_use_skill uses, with the prefix already in the string rather than added
 * here, because the leading character is the thing being chosen: '.' is this server's voiced
 * commands and '/' is the client's own.
 *
 * VALIDATED AGAIN even though the page and the host both did it. This is the one path where the
 * panel puts arbitrary-ish text into the game as the player, and the checks are cheap next to
 * what a missed one would allow -- the character set has no newline, so a line cannot become two
 * commands, and no way to address anybody.
 */
static void do_say(const char *line)
{
    int i, cleared;

    if (!line || (line[0] != '.' && line[0] != '/')) {
        log_line("say refused: not a command line");
        return;
    }
    for (i = 1; line[i]; i++) {
        const char c = line[i];
        const int ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                       (c >= '0' && c <= '9') || c == ' ' || c == 0x27 ||
                       c == '-' || c == '.' || c == '_';
        if (!ok || i >= L2CHILL_CMD_ARG_MAX - 1) {
            log_line("say refused: the line is not a command");
            return;
        }
    }
    if (i < 2) {
        log_line("say refused: nothing after the prefix");
        return;
    }

    cleared = g_chat_open;
    begin_synthesis((g_chat_open ? L2_CHAT_CLEAR : 1) + lstrlenA(line) + 1);
    open_chat_line();
    for (i = 0; line[i]; i++)
        synth_char((wchar_t)(unsigned char)line[i]);
    synth_vk(VK_RETURN);
    g_chat_open = 0;

    g_synth_what = "command";
    g_synth_watch_until = GetTickCount() + 3000;
    log_line("say: typed %s%s", line,
             cleared ? " (chat line was open, cleared it first)" : "");
}

static void do_use_skill(const char *name)
{
    static const wchar_t prefix[] = L"/useskill ";
    int i, cleared;

    if (!name[0]) {
        log_line("use skill asked for with no name");
        return;
    }
    for (i = 0; name[i]; i++) {
        const char c = name[i];
        /* 0x27 is the apostrophe, spelled as its code rather than escaped: several skills are
         * named with one ("Dwarven Craft" is not, but "Wind Walk"'s relatives are), and an
         * escaped quote in this position has already been mangled once in transit. */
        const int ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                       (c >= '0' && c <= '9') || c == ' ' || c == 0x27 ||
                       c == '-' || c == '.';
        if (!ok || i >= L2CHILL_CMD_ARG_MAX - 1) {
            log_line("use skill refused: the name is not one");
            return;
        }
    }
    /* Leading punctuation is what would turn this into a different command. */
    if (name[0] == '-' || name[0] == '.' || name[0] == 0x27 || name[0] == ' ') {
        log_line("use skill refused: the name starts with punctuation");
        return;
    }

    /* Set BEFORE the first key and left to expire, for the reason spelled out in
     * do_target_self: SendInput queues, and clearing the deadline early lets the masks eat our
     * own keystrokes. */
    /* Read BEFORE open_chat_line clears it, because whether the line had to be cleared is the
     * one thing worth knowing when a cast is reported as not working. */
    cleared = g_chat_open;

    begin_synthesis((g_chat_open ? L2_CHAT_CLEAR : 1) + 10 + lstrlenA(name) + 1);
    open_chat_line();
    for (i = 0; prefix[i]; i++)
        synth_char(prefix[i]);
    for (i = 0; name[i]; i++)
        synth_char((wchar_t)(unsigned char)name[i]);
    synth_vk(VK_RETURN);
    g_chat_open = 0;

    /* What we DID; the outbound watcher above reports what came of it. Two lines rather than
     * one, deliberately -- the previous single line claimed an outcome it had not observed. */
    g_synth_what = "/useskill";
    g_synth_watch_until = GetTickCount() + 3000;
    log_line("use skill: typed /useskill %s%s", name,
             cleared ? " (chat line was open, cleared it first)" : "");
}

/* Defined further down, beside the cipher state and the send hook they depend on. Declared here
 * because the command dispatcher below has to ASK whether a packet is possible before deciding
 * between sending one and typing. */
static int can_inject(void);
static int queue_use_skill(unsigned int skill_id);
static int queue_action(unsigned int obj_id);
static int queue_move(int tx, int ty);
static int queue_use_item(unsigned int obj_id);
static int queue_auto_shot(unsigned int item_id, int on);
static int queue_bar_action(unsigned int code);
static int queue_pet_skill(unsigned int action_id);
static int queue_pet_transfer(int give, unsigned int obj_id, unsigned int count);
static int queue_drop_item(unsigned int obj_id, unsigned int count);
static int queue_pledge(unsigned int verb, const char *name, const char *extra);
static int queue_party_name(unsigned int verb, unsigned int obj);
static int queue_assist(unsigned int member_obj);
static int queue_item_count(unsigned int opcode, unsigned int obj, unsigned int count);
static int queue_dlg_answer(unsigned int msg_id, int yes, unsigned int request_id);
static int queue_bypass(const char *text);
static int queue_shop_buy(unsigned int list_id, unsigned int item_id, unsigned int count);
static int queue_shop_sell(unsigned int list_id, unsigned int obj, unsigned int count);
static int queue_msell_pick(unsigned int list_id, unsigned int entry_id, unsigned int amount);
static int queue_say(int type, const char *text, const char *to);
static int queue_set_crest(const unsigned char *img, unsigned int n);
static const char *party_member_name(unsigned int obj);
static int queue_make_macro(unsigned int id, const char *name,
                            const struct l2chill_macro_line *lines, unsigned int n);
static int simple_packet_d(unsigned int opcode, unsigned int value);
static int simple_packet(unsigned int opcode, int arg, unsigned int sub);
static void bridge_kick(void);
static void inject_d(int at, unsigned int v);
static int inject_done(int framed);

/* Polled from the render thread, which is already running every frame and is a safe place to
 * be typing from. One action per change of the counter, so a command cannot repeat. */
static unsigned int g_refresh_bag_at;   /* GetTickCount() at which to ask for the bag (0 = no) */

static void run_panel_commands_locked(void);

/* Every packet builder writes g_inject; the network thread sends it from bridge_pump. So the whole
 * command dispatch -- build AND kick -- runs under the bridge lock (recursive, so bridge_pump
 * re-enters). And a packet still waiting (a WOULDBLOCK or a short write) is pushed first: while it
 * is pending, the next command WAITS rather than overwriting it. */
static void run_panel_commands(void)
{
    bridge_lock();
    if (g_inject_len > 0)
        bridge_kick();
    if (g_inject_len == 0)
        run_panel_commands_locked();
    bridge_unlock();
}

static void run_panel_commands_locked(void)
{
    static unsigned int seen;
    unsigned int seq;

    if (g_refresh_bag_at && (int)(GetTickCount() - g_refresh_bag_at) >= 0) {
        g_refresh_bag_at = 0;
        if (can_inject() && simple_packet(0x0F, -1, 0))   /* RequestItemList -> ItemList */
            bridge_kick();
    }
    if (!g_frame)
        return;
    seq = g_frame->cmd_seq;
    if (seq == seen)
        return;
    seen = seq;

    switch (g_frame->cmd_type) {
    case L2CHILL_CMD_TARGET_SELF:
        /* The packet when we can, the chat line when we cannot. Clicking your own vitals card
         * is a click on yourself, and Action carries the object id -- which is exact, where a
         * name is not: two players can share one, and "/target" would pick whichever the server
         * found first. */
        if (g_vitals.have && can_inject() && queue_action(g_vitals.obj_id)) {
            bridge_kick();
            log_line("target self: sent Action on %u", g_vitals.obj_id);
        }
        else
            do_target_self();
        break;
    case L2CHILL_CMD_AUTO_SHOT: {
        /* cmd_num carries the item id and cmd_arg carries "1" or "0". The state is the
         * server's, so nothing is remembered here -- the panel asks, and the next ItemList
         * says whether it took. */
        const int on = (g_frame->cmd_arg[0] == '1');
        if (g_frame->cmd_num && can_inject() && queue_auto_shot(g_frame->cmd_num, on)) {
            bridge_kick();
            log_line("auto shot: item %u %s", g_frame->cmd_num, on ? "ON" : "OFF");
        } else {
            log_line("auto shot %u: the bridge could not carry it", g_frame->cmd_num);
        }
    }
        break;

    case L2CHILL_CMD_DO_ACTION:
        /* No fallback to typing, unlike a skill. There is no chat command for "attack what I
         * have targeted" -- the client's own bar sends a packet and so do we -- so a refusal
         * here is reported rather than papered over. */
        if (g_frame->cmd_num && can_inject() && queue_bar_action(g_frame->cmd_num)) {
            bridge_kick();
            log_line("action: sent code %u", g_frame->cmd_num);
        } else {
            log_line("action %u: refused (no target, or the bridge is not carrying)",
                     g_frame->cmd_num);
        }
        break;

    case L2CHILL_CMD_CHAR_START: {
        /* Character-select "Start": bring the client forward (SendInput goes to the focused
         * window; we own this window, so the foreground request is honoured) and tap Enter. */
        if (g_hwnd) {
            SetForegroundWindow(g_hwnd);
            Sleep(60);
        }
        begin_synthesis(1);
        synth_vk((WORD)VK_RETURN);
        log_line("char start: Enter pressed on the character-select screen");
    }
        break;

    case L2CHILL_CMD_MOVE: {
        /* cmd_arg is "x,y" (world coordinates, either may be negative). Parse two signed
         * decimals with a tiny hand-rolled scanner -- no sscanf in this TU. */
        int vals[2] = {0, 0}, vi = 0, sign = 1, have = 0;
        long acc = 0;
        const char *p = g_frame->cmd_arg;
        for (;; p++) {
            char c = *p;
            if (c == '-' && !have) {
                sign = -1;
            } else if (c >= '0' && c <= '9') {
                acc = acc * 10 + (c - '0');
                have = 1;
            } else {
                if (have && vi < 2)
                    vals[vi++] = (int)(acc * sign);
                acc = 0; sign = 1; have = 0;
                if (c == 0)
                    break;
            }
        }
        if (vi >= 2 && can_inject() && queue_move(vals[0], vals[1])) {
            bridge_kick();
            log_line("move: walking to %d, %d", vals[0], vals[1]);
        } else {
            log_line("move: refused (no position yet, or the bridge is not carrying)");
        }
    }
        break;

    case L2CHILL_CMD_PET_SKILL:
        if (g_frame->cmd_num && can_inject() && queue_pet_skill(g_frame->cmd_num)) {
            bridge_kick();
            log_line("pet skill: sent RequestActionUse %u", g_frame->cmd_num);
        } else {
            log_line("pet skill %u: refused", g_frame->cmd_num);
        }
        break;

    case L2CHILL_CMD_MACRO_DEL:
        if (g_frame->cmd_num && can_inject() && simple_packet_d(0xC2, g_frame->cmd_num)) {
            bridge_kick();
            log_line("macro: asked to delete %u", g_frame->cmd_num);
        } else {
            log_line("macro delete %u: the bridge could not carry it", g_frame->cmd_num);
        }
        break;

    case L2CHILL_CMD_QUEST_ABORT:
        /* RequestQuestAbort (0x64): one D, the quest id. The server answers with a fresh
         * QuestList, so nothing is removed here -- the list the player sees next is the
         * server's, which is the only one that can be right. */
        if (g_frame->cmd_num && can_inject() && simple_packet_d(0x64, g_frame->cmd_num)) {
            bridge_kick();
            log_line("quest: asked to abort %u", g_frame->cmd_num);
        } else {
            log_line("quest abort %u: the bridge could not carry it", g_frame->cmd_num);
        }
        break;

    case L2CHILL_CMD_CLAN_REFRESH:
        /* RequestPledgeMemberList (0x3c) has no payload at all; RequestPledgeWarList is the
         * 0xd0 family with a two-byte sub-opcode and two D, the second selecting the tab -- 0
         * is "clans we declared on", which is the list a player means by "our wars". */
        if (can_inject() && simple_packet(0x3C, -1, 0)) {
            bridge_kick();
            log_line("clan: asked for the member list");
        }
        break;

    case L2CHILL_CMD_PET_USE:
        if (g_frame->cmd_num && can_inject() && simple_packet_d(0x8A, g_frame->cmd_num)) {
            bridge_kick();
            log_line("pet use: sent RequestPetUseItem on %u", g_frame->cmd_num);
        } else {
            log_line("pet use %u: the bridge could not carry it", g_frame->cmd_num);
        }
        break;

    case L2CHILL_CMD_PLEDGE: {
        /* "name" or "name|extra". Split here rather than in the builder so the builder takes two
         * plain strings and cannot be handed a half-parsed one. */
        char arg[L2CHILL_CMD_ARG_MAX], *extra = 0;
        int i;

        lstrcpynA(arg, g_frame->cmd_arg, sizeof(arg));
        for (i = 0; arg[i]; i++) {
            if (arg[i] == '|') { arg[i] = 0; extra = arg + i + 1; break; }
        }
        /* The grade list is the one verb here that names nobody -- see queue_pledge -- so the
         * "there must be a subject" test is asked of the others only. */
        if ((arg[0] || g_frame->cmd_num == L2CHILL_PLEDGE_GRADES) &&
            can_inject() && queue_pledge(g_frame->cmd_num, arg, extra)) {
            bridge_kick();
            log_line("pledge: verb %u on \"%s\"%s%s", g_frame->cmd_num, arg,
                     extra ? " -> " : "", extra ? extra : "");
        } else {
            log_line("pledge verb %u on \"%s\": refused", g_frame->cmd_num, arg);
        }
    }
        break;

    /* "listId|quantity" beside an id in cmd_num. Both numbers are parsed here rather than in the
     * builders, so a builder cannot be handed a half-parsed one -- the same split the pledge
     * verbs make. */
    case L2CHILL_CMD_SHOP_BUY:
    case L2CHILL_CMD_SHOP_SELL:
    case L2CHILL_CMD_MSELL_PICK: {
        unsigned int list_id = 0, count = 0;
        int i, bar = -1;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++)
            if (g_frame->cmd_arg[i] == '|') { bar = i; break; }
        if (bar > 0) {
            for (i = 0; i < bar; i++) {
                if (g_frame->cmd_arg[i] < '0' || g_frame->cmd_arg[i] > '9') { list_id = 0; break; }
                list_id = list_id * 10 + (unsigned int)(g_frame->cmd_arg[i] - '0');
            }
            for (i = bar + 1; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
                if (g_frame->cmd_arg[i] < '0' || g_frame->cmd_arg[i] > '9') { count = 0; break; }
                count = count * 10 + (unsigned int)(g_frame->cmd_arg[i] - '0');
                if (count > 1000000000u) { count = 0; break; }
            }
        }

        /* ONLY WHILE THE MATCHING LIST IS OPEN. The server checks this too; the point of
         * checking here is that a page which has lost track of what is on screen cannot spend
         * the player's adena in a shop, or their materials in an exchange, that they closed. */
        {
            const int is_msell = (g_frame->cmd_type == L2CHILL_CMD_MSELL_PICK);
            const unsigned int open_list = is_msell ? g_frame->msell_list_id
                                                    : g_frame->shop_list_id;
            const int have = is_msell ? (g_frame->msell_count > 0)
                                      : (g_frame->shop_kind != L2CHILL_SHOP_NONE);
            if (!count || !have || list_id != open_list) {
                log_line("%s: refused (nothing open, or the wrong list)",
                         is_msell ? "multisell" : "shop");
                break;
            }

            {
                const int buying = (g_frame->cmd_type == L2CHILL_CMD_SHOP_BUY);
                const int sent = can_inject() &&
                    (is_msell ? queue_msell_pick(list_id, g_frame->cmd_num, count)
                     : buying ? queue_shop_buy(list_id, g_frame->cmd_num, count)
                              : queue_shop_sell(list_id, g_frame->cmd_num, count));
                if (sent) {
                    bridge_kick();
                    log_line("%s: %u x%u from list %u",
                             is_msell ? "multisell" : buying ? "buying" : "selling",
                             g_frame->cmd_num, count, list_id);
                } else {
                    /* The sell side also lands here when the object is not in the bag we track,
                     * which is the check queue_shop_sell makes before it will name an item id. */
                    log_line("%s %u refused",
                             is_msell ? "multisell" : buying ? "shop buy" : "shop sell",
                             g_frame->cmd_num);
                }
            }
        }
    }
        break;

    case L2CHILL_CMD_TARGET_OBJ: {
        /* The same packet a mouse click on that player sends, on an id the page took from the
         * party roster -- and checked against that roster again here. The check is the command:
         * without it this is "click anything the client knows about", which is a different and
         * much larger thing than "click the person whose row I pressed". */
        const unsigned int obj = g_frame->cmd_num;
        const char *who = party_member_name(obj);
        /* AND ANYTHING ON THE RADAR, which widens the bound without weakening it. The check has
         * always been the command -- without one this is "click anything the client knows
         * about" -- and the radar is not a wider door than the roster was: both are lists the
         * SERVER told us about, and this one is the same list the page can see. What it is not
         * is an arbitrary id from a page that has been tampered with. */
        int on_radar = 0;
        {
            unsigned int i;
            for (i = 0; i < g_frame->radar_count && i < L2CHILL_RADAR_MAX; i++)
                if (g_frame->radar[i].obj == obj) { on_radar = 1; break; }
        }

        if ((who || on_radar) && can_inject() && queue_action(obj)) {
            bridge_kick();
            log_line("target: sent Action on %s (%u)", who ? who : "a radar contact", obj);
        } else {
            log_line("target %u: %s", obj,
                     (who || on_radar) ? "the bridge could not carry it"
                                       : "not on the party roster or the radar");
        }
    }
        break;

    case L2CHILL_CMD_PARTY: {
        /* The object id arrives as decimal text beside a numeric verb -- see the note in
         * shareframe.h for why the subject is an id and not a name. Parsed here rather than in the
         * builder so the builder takes two numbers and cannot be handed a half-parsed one. */
        unsigned int obj = 0;
        int i;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
            if (g_frame->cmd_arg[i] < '0' || g_frame->cmd_arg[i] > '9') { obj = 0; break; }
            obj = obj * 10 + (unsigned int)(g_frame->cmd_arg[i] - '0');
            if (obj > 0x7FFFFFFFu) { obj = 0; break; }
        }
        if (obj && can_inject() && queue_party_name(g_frame->cmd_num, obj)) {
            bridge_kick();
            log_line("party: verb %u on %s (%u)", g_frame->cmd_num,
                     party_member_name(obj), obj);
        } else {
            log_line("party verb %u on %u: refused", g_frame->cmd_num, obj);
        }
    }
        break;

    case L2CHILL_CMD_ASSIST: {
        /* Take a member's target. Refused when they are not on the roster, and equally when we
         * have never seen them select anything -- see queue_assist for why the second is a
         * refusal rather than a guess. */
        const unsigned int obj = g_frame->cmd_num;
        const char *who = party_member_name(obj);

        if (who && can_inject() && queue_assist(obj)) {
            bridge_kick();
            log_line("assist: took %s's target", who);
        } else {
            log_line("assist %u: %s", obj,
                     who ? "nothing known for them to be targeting" : "not on the party roster");
        }
    }
        break;

    case L2CHILL_CMD_CREST_SET: {
        /* RequestSetPledgeCrest: D length, then the bytes. A length of ZERO is legal and is how
         * the game deletes a crest, so this deliberately does not treat an empty payload as
         * nothing to do -- the packet is still sent, and the server answers "crest deleted".
         *
         * The bytes are copied out of the frame before use: another process writes that block. */
        unsigned char img[L2CHILL_CREST_BYTES];
        const unsigned int n = g_frame->set_crest_len;

        if (n > L2CHILL_CREST_BYTES) {
            log_line("crest: %u bytes is more than the game accepts", n);
            break;
        }
        if (n)
            memcpy(img, g_frame->set_crest, n);
        if (can_inject() && queue_set_crest(img, n)) {
            bridge_kick();
            log_line("crest: sent %u bytes", n);
        } else {
            log_line("crest: the bridge could not carry it");
        }
    }
        break;

    case L2CHILL_CMD_BYPASS: {
        /* Copied out before use: another process writes that block, and this string is a token
         * the server will accept exactly once -- reading it twice from under a writer would be
         * the one way to corrupt something that cannot be retried. */
        char link[L2CHILL_BYPASS_MAX];

        lstrcpynA(link, g_frame->bypass, sizeof(link));
        if (link[0] && can_inject() && queue_bypass(link)) {
            bridge_kick();
            log_line("bypass: sent %d chars", lstrlenA(link));
        } else {
            log_line("bypass refused (%d chars)", lstrlenA(link));
        }
    }
        break;

    case L2CHILL_CMD_DLG_ANSWER: {
        /* cmd_num is the message id and cmd_arg is "answer|requestId", both decimal -- the same
         * two-number shape the privilege verb uses. */
        unsigned int req = 0;
        int yes = 0, i;
        const char *bar = 0;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
            if (g_frame->cmd_arg[i] == '|') { bar = g_frame->cmd_arg + i + 1; break; }
            if (g_frame->cmd_arg[i] == '1') yes = 1;
        }
        for (i = 0; bar && bar[i] >= '0' && bar[i] <= '9'; i++)
            req = req * 10 + (unsigned int)(bar[i] - '0');

        if (can_inject() && queue_dlg_answer(g_frame->cmd_num, yes, req)) {
            bridge_kick();
            log_line("dialog: answered %s to message %u (request %u)",
                     yes ? "yes" : "no", g_frame->cmd_num, req);
        } else {
            log_line("dialog answer to %u: refused", g_frame->cmd_num);
        }
    }
        break;

    case L2CHILL_CMD_DESTROY_ITEM:
    case L2CHILL_CMD_CRYSTALLIZE: {
        /* Both are D object id, D count -- the drop's shape without the position, because neither
         * puts anything anywhere. cmd_num carries the object id and cmd_arg the count as decimal
         * text, exactly as the drop does. */
        const int crystal = (g_frame->cmd_type == L2CHILL_CMD_CRYSTALLIZE);
        unsigned int count = 0;
        int i;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
            if (g_frame->cmd_arg[i] < '0' || g_frame->cmd_arg[i] > '9') { count = 0; break; }
            count = count * 10 + (unsigned int)(g_frame->cmd_arg[i] - '0');
            if (count > 0x7FFFFFFFu) { count = 0; break; }
        }
        if (g_frame->cmd_num && count && can_inject() &&
            queue_item_count(crystal ? 0x72 : 0x59, g_frame->cmd_num, count)) {
            bridge_kick();
            log_line("%s: %u of object %u", crystal ? "crystallize" : "destroy",
                     count, g_frame->cmd_num);
        } else {
            log_line("%s of object %u refused", crystal ? "crystallize" : "destroy",
                     g_frame->cmd_num);
        }
    }
        break;

    case L2CHILL_CMD_CREST_GET:
        /* RequestPledgeCrest: one D, the id out of the clan header. The header carries the id and
         * never the image, so the window knows a crest exists and cannot draw it until this. */
        if (g_frame->cmd_num && can_inject() && simple_packet_d(0x68, g_frame->cmd_num)) {
            bridge_kick();
            log_line("crest: asked for %u", g_frame->cmd_num);
        }
        break;

    case L2CHILL_CMD_SAY2: {
        /* The line travels in its own block, so unlike every other command here the argument is
         * not in cmd_arg. Copied out before it is used: the host writes that block from another
         * process and nothing stops it writing again while we read. */
        char text[L2CHILL_CHAT_TEXT], to[L2CHILL_CHAT_NAME];
        const int type = g_frame->say_type;

        lstrcpynA(text, g_frame->say_text, sizeof(text));
        lstrcpynA(to, g_frame->say_to, sizeof(to));
        if (can_inject() && queue_say(type, text, to)) {
            bridge_kick();
            log_line("say: channel %d, %d bytes%s%s", type, lstrlenA(text),
                     to[0] ? " to " : "", to[0] ? to : "");
        } else {
            log_line("say on channel %d: refused", type);
        }
    }
        break;

    case L2CHILL_CMD_SEND_KEY: {
        /* A key the CLIENT's own UI listens for, for the windows that have no packet.
         *
         * Bounded to F1-F12, A-Z and 0-9. That is not a formality: it is what keeps this from
         * being a general "act as the player" hole. Enter, Escape, Tab and the movement keys are
         * all refused, so this can open a window and cannot fight, walk, talk or confirm. */
        const unsigned int vk = g_frame->cmd_num;
        const int ok = (vk >= VK_F1 && vk <= VK_F12) ||
                       (vk >= 'A' && vk <= 'Z') || (vk >= '0' && vk <= '9');
        int alt = 0, ctrl = 0, shift = 0, i;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
            if (g_frame->cmd_arg[i] == 'a') alt = 1;
            else if (g_frame->cmd_arg[i] == 'c') ctrl = 1;
            else if (g_frame->cmd_arg[i] == 's') shift = 1;
        }
        if (!ok) {
            log_line("send key: refused vk 0x%02X -- not a window key", vk);
            break;
        }
        /* The modifiers are pressed AROUND the key rather than sent as part of it: SendInput has
         * no combined form, and the client reads the modifier state at the moment the key
         * arrives. Released in reverse order, which is what a real keyboard does. */
        begin_synthesis(4);
        if (alt)   synth_key_down(VK_MENU);
        if (ctrl)  synth_key_down(VK_CONTROL);
        if (shift) synth_key_down(VK_SHIFT);
        synth_vk((WORD)vk);
        if (shift) synth_key_up(VK_SHIFT);
        if (ctrl)  synth_key_up(VK_CONTROL);
        if (alt)   synth_key_up(VK_MENU);
        log_line("send key: %s%s%svk 0x%02X",
                 alt ? "ALT+" : "", ctrl ? "CTRL+" : "", shift ? "SHIFT+" : "", vk);
    }
        break;

    case L2CHILL_CMD_SAY: {
        char line[L2CHILL_CMD_ARG_MAX];
        lstrcpynA(line, g_frame->cmd_arg, sizeof(line));
        do_say(line);
    }
        break;

    case L2CHILL_CMD_MACRO_MAKE: {
        /* Copied out before use, exactly as USE_SKILL's name is: the host may already be writing
         * the next command, and a name that changed halfway through being read would be two
         * macros spliced together. */
        char name[sizeof(g_frame->macro_make_name)];
        struct l2chill_macro_line lines[L2CHILL_MACRO_MAKE_MAX];
        unsigned int n = g_frame->macro_make_count, i;

        lstrcpynA(name, g_frame->macro_make_name, sizeof(name));
        if (n > L2CHILL_MACRO_MAKE_MAX)
            n = L2CHILL_MACRO_MAKE_MAX;
        for (i = 0; i < n; i++) {
            lines[i].type = g_frame->macro_make_lines[i].type;
            lines[i].d1   = g_frame->macro_make_lines[i].d1;
            lstrcpynA(lines[i].text, g_frame->macro_make_lines[i].text,
                      sizeof(lines[i].text));
        }

        /* cmd_num is the macro id: 0 creates, anything else edits that one in place. It is free
         * for this command -- the name and the lines have their own block -- so carrying the id
         * here cost no frame change. */
        if (can_inject() && queue_make_macro(g_frame->cmd_num, name, lines, n)) {
            bridge_kick();
            log_line("macro: asked to %s \"%s\" with %u line(s)",
                     g_frame->cmd_num ? "edit" : "create", name, n);
        } else {
            log_line("macro %s \"%s\": refused (%u line(s), or the bridge is not carrying)",
                     g_frame->cmd_num ? "edit" : "create", name, n);
        }
    }
        break;

    case L2CHILL_CMD_DROP_ITEM: {
        /* Same cmd_arg count parse as the pet transfers below. Separate case rather than folded
         * in with them because the packet is a different shape and, unlike those two, this one
         * needs the character's POSITION -- which is the whole reason the page cannot build it. */
        unsigned int n = 0;
        int i;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
            if (g_frame->cmd_arg[i] < '0' || g_frame->cmd_arg[i] > '9') { n = 0; break; }
            n = n * 10 + (unsigned int)(g_frame->cmd_arg[i] - '0');
            if (n > 0x7FFFFFFFu) { n = 0; break; }
        }
        if (g_frame->cmd_num && n && can_inject() && queue_drop_item(g_frame->cmd_num, n)) {
            bridge_kick();
            log_line("drop: %u of object %u at %d,%d,%d", n, g_frame->cmd_num,
                     g_vitals.x, g_vitals.y, g_vitals.z);
        } else {
            log_line("drop of object %u: refused (count %u, position known %d)",
                     g_frame->cmd_num, n, g_vitals.have);
        }
    }
        break;

    case L2CHILL_CMD_PET_GIVE:
    case L2CHILL_CMD_PET_TAKE: {
        /* The count arrives as decimal text in cmd_arg, the same way the shot flag does. Parsed
         * here rather than trusted: this is shared memory, and a value that came from a frame
         * written by something other than our host would otherwise go straight into a packet. */
        const int give = (g_frame->cmd_type == L2CHILL_CMD_PET_GIVE);
        unsigned int n = 0;
        int i;

        for (i = 0; i < L2CHILL_CMD_ARG_MAX && g_frame->cmd_arg[i]; i++) {
            if (g_frame->cmd_arg[i] < '0' || g_frame->cmd_arg[i] > '9') { n = 0; break; }
            n = n * 10 + (unsigned int)(g_frame->cmd_arg[i] - '0');
            if (n > 0x7FFFFFFFu) { n = 0; break; }
        }
        if (g_frame->cmd_num && n && can_inject() &&
            queue_pet_transfer(give, g_frame->cmd_num, n)) {
            bridge_kick();
            log_line("pet %s: %u of object %u", give ? "give" : "take", n, g_frame->cmd_num);
        } else {
            log_line("pet %s of object %u: refused (count %u, or the bridge is not carrying)",
                     give ? "give" : "take", g_frame->cmd_num, n);
        }
    }
        break;

    case L2CHILL_CMD_USE_ITEM: {
        /* cmd_num is the ITEM id (config is written in item ids). UseItem needs the OBJECT id, so
         * resolve it through the inventory (filled by ItemList 0x1B). A miss means the bag hasn't
         * been sent yet -- opening the inventory in-game once triggers an ItemList. */
        unsigned int obj = find_item_object(g_frame->cmd_num);
        if (obj && can_inject() && queue_use_item(obj)) {
            bridge_kick();
            log_line("use item: id %u -> obj %u, sent UseItem", g_frame->cmd_num, obj);
        } else if (!obj) {
            log_line("use item %u: not in inventory cache -- open your bag once to load it",
                     g_frame->cmd_num);
        } else {
            log_line("use item %u: the bridge could not carry it", g_frame->cmd_num);
        }
        break;
    }

    case L2CHILL_CMD_USE_SKILL: {
        /* Copied out before use: the host may be writing the next one already, and a string
         * that changed halfway through being typed would be two skills spliced together. */
        char name[L2CHILL_CMD_ARG_MAX];
        const unsigned int id = g_frame->cmd_num;
        lstrcpynA(name, g_frame->cmd_arg, sizeof(name));

        /* A real packet once the cipher key has proved itself, and the chat line until then.
         * The packet route is instant, needs no chat, and cannot be disturbed by whatever the
         * player happens to be typing -- which is the whole reason for the last three stages. */
        if (id && can_inject() && queue_use_skill(id)) {
            bridge_kick();
            log_line("use skill %u (%s): sent as a packet", id, name);
        }
        else
            do_use_skill(name);
    }
        break;
    default:
        log_line("unknown panel command %u", g_frame->cmd_type);
        break;
    }
}

/* One decrypted packet from the server. For now this counts what it sees and reads the
 * character's own vitals; targets, buffs and the radar hang off the same place. */
/* Everything the DLL holds ON BEHALF OF ONE CHARACTER, dropped when they leave the world.
 *
 * Separate from forget_character only because these globals are declared below it. A roster or a
 * clan left in place here would be refilled from a stale slot the moment a single update packet
 * arrived for the NEXT character -- PartySmallWindowUpdate names a member by object id and would
 * happily land in a slot belonging to somebody who logged out ten minutes ago. */
static void clear_character_state(void)
{
    ZeroMemory(&g_party, sizeof(g_party));
    ZeroMemory(&g_clan, sizeof(g_clan));
    ZeroMemory(&g_pet, sizeof(g_pet));
    ZeroMemory(&g_dye, sizeof(g_dye));
    ZeroMemory(&g_clan_detail, sizeof(g_clan_detail));
    g_clan_detail.privs = -1;
    ZeroMemory(&g_chat, sizeof(g_chat));
    ZeroMemory(&g_sys, sizeof(g_sys));
    /* THE MACROS, which were missed and are the one thing here a player can SEE belonged to
     * somebody else. Everything above is refilled by a packet within seconds of the next
     * character appearing -- a stale party slot or clan row is overwritten before anybody reads
     * it. MacroList is not: the server sends it once, on request, so a character with no macros
     * of their own is never sent anything, and the previous character's list simply stayed on
     * screen. Republished immediately rather than only zeroed, because the page is told what the
     * frame holds and an empty list has to be said out loud. */
    ZeroMemory(&g_macros, sizeof(g_macros));
    publish_macros();
}

#ifdef MYTHIC_NO_CRYPT
/* The ONLY packets the farm bot needs: vitals, target, the radar (npc/move/spawn) and death.
 * Every other handler (inventory, buffs, skill list, clan, pet, shop, party, chat, quests...)
 * is skipped on MythicLand -- those complex list parsers read MythicLand's slightly-different
 * layouts and write past fixed buffers, which corrupts the heap and crashes L2.exe later (no
 * synchronous fault for __except to catch). The bot uses none of them. */
static int l2b_essential(unsigned char op)
{
    switch (op) {
    case 0x04:                          /* UserInfo    -> vitals + own position */
    case 0x0E:                          /* StatusUpdate-> vitals + target HP     */
    case 0x16:                          /* NpcInfo     -> radar                  */
    case 0x03:                          /* CharInfo    -> other players on the radar */
    case 0xA6:                          /* MyTargetSelected                      */
    case 0x2A:                          /* TargetUnselected                      */
    case 0x01:                          /* MoveToLocation -> radar               */
    case 0x60:                          /* MoveToPawn -> radar: a move TOWARD another character (the
                                         * server's follow, an attack-move). Without it our own
                                         * position froze for the whole of a party follow and the
                                         * leader's during every attack-move (2026-09-21). */
    case 0x47: case 0x61:               /* StopMove / ValidateLocation -> radar  */
    case 0x06:                          /* Die                                   */
    case 0x12:                          /* DeleteObject -> radar                 */
    case 0x0D:                          /* GetItem (someone took it)             */
    case 0x0B: case 0x0C:               /* SpawnItem / DropItem -> loot          */
    case 0x1B:                          /* ItemList -> inventory, so use_item can resolve item_id ->
                                         * object id (find_item_object). Bounds-checked.               */
    case 0x27:                          /* InventoryUpdate -> the bag stays LIVE as we pick up, drink
                                         * and level soul crystals. The parser that crashed early on
                                         * was replaced by the bounds-checked one above (count * 38
                                         * <= len, writes clamped to items[]); the Interlude layout
                                         * is the 36-byte ItemList entry behind a 2-byte change.    */
    case 0x58:                          /* SkillList -> the character's LEARNED skills, so the console
                                         * dropdowns list only what this char knows. parse_skill_list
                                         * validates count*13 <= len and clamps to skills[160] -> no OOB. */
    /* Added for the farm brain's buff-aware rebuff (#17) and summon control (#7/#28). All four
     * parsers are bounds-checked and clamp their writes to fixed arrays (parse_effect_icons ->
     * buffs[40], parse_pet_* -> g_pet, parse_party_spelled -> pet_effects[24]), so even if a
     * MythicLand layout quirk misreads a field the worst case is garbage VALUES, never an OOB
     * write -- unlike the inventory handler that forced this whitelist in the first place. */
    case 0x7F:                          /* MagicEffectIcons -> our buffs         */
    case 0xB1: case 0xB5:               /* PetInfo / PetStatusUpdate -> summon    */
    case 0xB6:                          /* PetDelete -> summon gone, so read_pet clears and the bot
                                         * can auto-resummon (without this it lingered forever)     */
    case 0xEE:                          /* PartySpelled -> summon's own effects + party members' buffs */
    /* THE PARTY (support role, 2026-09-18). All five roster packets and TargetSelected: the
     * parsers clamp to party_members[L2CHILL_PARTY_MAX] and check `after + N <= len` before each
     * read; the layouts were checked line by line against the Orion (Interlude) source. */
    case 0x4E: case 0x4F: case 0x50: case 0x51: case 0x52:
    case 0x29:                          /* TargetSelected -> what each member has selected (assist) */
    case 0x39:                          /* AskJoinParty -> the pending invitation (auto-accept from a friend) */
    case 0xED:                          /* ConfirmDlg -> the pending question: a party member's RESURRECTION
                                         * offer is answered by the bot (DlgAnswer). parse_ask bounds every
                                         * read against len (2026-10-01). */
    case 0x48:                          /* MagicSkillUser -> confirms OUR cast landed (cast_seq),
                                         * the reliable 'am I actually hitting it' signal */
    /* Chat + system messages, for the farm brain's alerts (whisper/general on death) and its drop/
     * adena tally. parse_creature_say and parse_system_message are both fully bounds-checked --
     * every read is guarded against len and every write clamps to a fixed ring -- so a MythicLand
     * layout quirk yields garbage VALUES at worst, never an OOB write. */
    case 0x4A:                          /* CreatureSay (Say2) -> chat ring                        */
    case 0x64:                          /* SystemMessage -> sys ring (adena/drop pickups etc.)    */
    case 0x05:                          /* Attack -> aggro ring (who hits us / the summon). Length-
                                         * guarded reads only, no writes past the fixed ring. */
    case 0xFE:                          /* ExFishing* (sub 0x13..0x16) -> fishing block. Only those
                                         * subs are parsed on MythicLand (parse_fishing is fully
                                         * length-guarded); the clan subs are compiled out. */
        return 1;
    default:
        return 0;
    }
}
#endif

static void on_inbound_packet(struct sock_watch *w, const unsigned char *body, int len)
{
    republish_if_pending();               /* the section was mapped: fill it (we are its only writer) */
    if (len < 1)
        return;
    w->packets++;
    w->seen[body[0]]++;

    /* MYTHIC_NO_CRYPT: this parser now runs on REAL plaintext for the first time. Any handler
     * that misreads a MythicLand-specific layout (a count/length field in a different place)
     * could read out of bounds and crash L2.exe, since we run in-process. Guard the whole
     * dispatch so a faulting handler skips its packet instead of taking the client down. */
    __try {
    /* Back at the character selection (CharSelectInfo): the world we were in is over. Not parsed --
     * the opcode alone says it -- so it is safe on MythicLand where the packet is not whitelisted. */
    if (body[0] == 0x13)
        forget_world("character selection");
#ifdef MYTHIC_NO_CRYPT
    if (!l2b_essential(body[0])) {
        /* skipped: not needed by the bot, and unsafe to parse on MythicLand (see l2b_essential) */
    } else
#endif
    if (body[0] == 0x04)
        parse_user_info(body, len);
    else if (body[0] == 0x0E)
        parse_status_update(body, len);
    else if (body[0] == 0x16)
        parse_npc_info(body, len);
    else if (body[0] == 0xA6)
        parse_my_target_selected(body, len);
    else if (body[0] == 0x2A)
        parse_target_unselected(body, len);
    /* Somebody near us picked a target. Read ONLY to answer assist, and published nowhere -- see
     * target_obj on the roster for why the page never sees this. */
    else if (body[0] == 0x29)
        parse_target_selected(body, len);
    else if (body[0] == 0x4A)
        parse_creature_say(body, len);
    else if (body[0] == 0x64)
        parse_system_message(body, len);
    /* The five invitations. One reader because they differ only in field order, and the panel
     * answers all of them the same way -- see parse_ask. */
    else if (body[0] == 0x39 || body[0] == 0x32 || body[0] == 0xA8 ||
             body[0] == 0x7D || body[0] == 0x5E || body[0] == 0xED)
        parse_ask(body, len);
    else if (body[0] == 0x6C)
        parse_pledge_crest(body, len);
    else if (body[0] == 0x7F)
        parse_effect_icons(body, len);
    else if (body[0] == 0x58)
        parse_skill_list(body, len);
    else if (body[0] == 0x1B)
        parse_item_list(body, len);
    else if (body[0] == 0x27)
        parse_inventory_update(body, len);
    else if (body[0] == 0x48)
        parse_magic_skill_use(body, len);
    else if (body[0] == 0x05)
        parse_attack(body, len);                     /* Attack: who hits us / the summon */
    /* THE WORLD, so the panel can answer "the nearest one". None of these existed here before
     * Next Target and Pick Up; every one is a packet we were already receiving and discarding.
     *
     * SpawnItem and DropItem are the same record behind a different prefix -- DropItem names the
     * dropper first -- which is the whole difference between offset 1 and offset 5. */
    else if (body[0] == 0x03)
        parse_char_info(body, len);                  /* CharInfo: somebody else's name */
    else if (body[0] == 0xE7) {
        parse_macro_list(body, len);
        publish_macros();
    }
    else if (body[0] == 0x80) {
        parse_quest_list(body, len);
        publish_quests();
    }
    /* The party. Nothing restores it at login -- a party does not survive a logout -- so this
     * is built entirely from live traffic, and 0x50 clearing the list is what lets a leader
     * change land, since the server resends the whole list rather than a delta. */
    else if (body[0] == 0x4E) {
        parse_party_all(body, len);
        publish_party();
    }
    else if (body[0] == 0x4F) {
        parse_party_add(body, len);
        publish_party();
    }
    else if (body[0] == 0x52) {
        parse_party_update(body, len);
        publish_party();
    }
    else if (body[0] == 0x51) {
        parse_party_del(body, len);
        publish_party();
    }
    else if (body[0] == 0x50) {
        ZeroMemory(&g_party, sizeof(g_party));
        publish_party();
    }
    /* The clan. 0x53 is the whole window in one packet and arrives unprompted at login. */
    else if (body[0] == 0x53) {
        parse_clan_all(body, len);
        publish_clan();
    }
    else if (body[0] == 0x55 || body[0] == 0x54) {
        parse_clan_member(body, len, body[0] == 0x54);
        publish_clan();
    }
    else if (body[0] == 0x56) {
        parse_clan_member_del(body, len);
        publish_clan();
    }
    else if (body[0] == 0xD0) {
        /* MultiSellList. Sharing an opcode number with the client's own 0xd0 (the pledge
         * requests) and nothing else -- these are different directions on the wire. */
        g_modal_at = GetTickCount();
        parse_multisell(body, len);
    }
    else if (body[0] == 0x30) {
        /* The answer to "what may this rank do". Nothing else on this connection sends 0x30. */
        parse_rank_privs(body, len);
    }
    else if (body[0] == 0x82) {
        /* DeleteAll: the roster is about to be resent. Emptying it rather than leaving it is
         * what makes broadcastClanStatus's wipe-and-rebuild land correctly. */
        g_clan.member_count = 0;
        g_clan.member_dropped = 0;
        publish_clan();
    }
    else if (body[0] == 0x88) {
        parse_clan_info_update(body, len);
        publish_clan();
    }
    /* The 0xFE family: a two-byte little-endian sub-opcode follows the opcode. */
    else if (body[0] == 0xFE && len >= 3 && body[2] == 0x00) {
        if (body[1] >= 0x13 && body[1] <= 0x16) {
            parse_fishing(body, len);          /* ExFishingStart / End / StartCombat / HpRegen */
        }
#ifdef MYTHIC_NO_CRYPT
        else if (0) {                          /* clan subs: not needed by the farm brain, not validated */
#else
        else if (body[1] == 0x39) {
#endif
            parse_clan_skills(body, len);
            publish_clan();
        } else if (body[1] == 0x3E) {
            parse_clan_wars(body, len);
            publish_clan();
        } else if (body[1] == 0x3B) {
            parse_clan_grades(body, len);
        } else if (body[1] == 0x3C) {
            parse_clan_power_info(body, len);
        } else if (body[1] == 0x3D) {
            parse_clan_member_info(body, len);
        }
    }
    /* The pet. 0xB0 is the OPEN TRIGGER and nothing else -- PetStatusShow carries only which
     * kind of summon it is, and the server sends it exactly when the owner double-clicks. */
    else if (body[0] == 0xB0) {
        g_pet_show++;
        publish_pet();
    }
    /* The summon's buffs. Not a pet packet by opcode -- PartySpelled is the party's -- but its
     * subject field says whose effects these are, and for a summon it is sent to the owner
     * whether or not there is a party. See parse_party_spelled. */
    else if (body[0] == 0xEE) {
        parse_party_spelled(body, len);
        publish_pet();
    }
    /* The dyes. Published through the vitals path because that is where the sheet's numbers are
     * written, and this is one more of them -- it simply arrives separately. */
    else if (body[0] == 0xE4) {
        parse_henna_info(body, len);
        publish_vitals("HennaInfo");
    }
    else if (body[0] == 0xB1) {
        parse_pet_info(body, len);
        publish_pet();
    }
    else if (body[0] == 0xB5) {
        parse_pet_status(body, len);
        publish_pet();
    }
    else if (body[0] == 0xB2) {
        parse_pet_items(body, len);
        publish_pet();
    }
    else if (body[0] == 0xB3) {
        parse_pet_inv_update(body, len);
        publish_pet();
    }
    else if (body[0] == 0xB6) {
        parse_pet_delete(body, len);
        publish_pet();
    }
    else if (body[0] == 0x0B)
        remember_ground_item(body, len, 1);          /* SpawnItem  */
    else if (body[0] == 0x0C)
        remember_ground_item(body, len, 5);          /* DropItem   */
    else if (body[0] == 0x0D && len >= 9)
        forget_object(rd32(body + 5));               /* GetItem: somebody took it */
    else if (body[0] == 0x12 && len >= 5) {
        unsigned int o = rd32(body + 1);
        forget_object(o);                            /* DeleteObject: left the world */
        if (o == g_pet.obj) {                        /* our summon left -> clear it so the bot resummons */
            ZeroMemory(&g_pet, sizeof(g_pet));
            publish_pet();
        }
    }
    else if (body[0] == 0x06 && len >= 5) {
        unsigned int o = rd32(body + 1);
        mark_dead(o);                                /* Die */
        /* SWEEPABLE (blue corpse = spoil succeeded): the Die packet carries a `sweepable` D at offset
         * 21 (opcode + objId + canTeleport + 3 fixed teleport Ds). Upgrade the cache mark to dead=2 so
         * the bot only sweeps confirmed-spoiled corpses. */
        if (len >= 25 && rd32(body + 21))
            mark_sweepable(o);
        /* DIAG (temporary): dump the Die packet's D fields so we can find where MythicLand puts the
         * sweepable flag -- it's the field that reads 1 when the corpse is blue/sweepable. */
        log_line("DIE obj=%u len=%d  D5=%u D9=%u D13=%u D17=%u D21=%u D25=%u D29=%u",
                 o, len,
                 len >= 9 ? rd32(body + 5) : 0xffffffffu, len >= 13 ? rd32(body + 9) : 0xffffffffu,
                 len >= 17 ? rd32(body + 13) : 0xffffffffu, len >= 21 ? rd32(body + 17) : 0xffffffffu,
                 len >= 25 ? rd32(body + 21) : 0xffffffffu, len >= 29 ? rd32(body + 25) : 0xffffffffu,
                 len >= 33 ? rd32(body + 29) : 0xffffffffu);
        if (o == g_pet.obj) {                        /* our summon just DIED -> clear it (a mob-kill sends
                                                      * Die, not always PetDelete) so auto-resummon fires */
            ZeroMemory(&g_pet, sizeof(g_pet));
            publish_pet();
        }
    }
    /* CharMoveToLocation writes the DESTINATION first and the current position second, so the
     * live coordinates are at 17 and not at 5. Reading the first three would have aimed every
     * "nearest" at where things were going rather than where they are. */
    else if (body[0] == 0x01 && len >= 29)
        move_object(rd32(body + 1), (int)rd32(body + 17), (int)rd32(body + 21),
                    (int)rd32(body + 25));
    else if ((body[0] == 0x47 || body[0] == 0x61) && len >= 17)
        move_object(rd32(body + 1), (int)rd32(body + 5), (int)rd32(body + 9),
                    (int)rd32(body + 13));           /* StopMove, ValidateLocation */
    /* MoveToPawn: D charObjId, D targetObjId, D distance, D x, D y, D z -- the mover's CURRENT
     * position as this leg starts (the destination is the target, `distance` short of it). */
    else if (body[0] == 0x60 && len >= 25) {
        const unsigned int mover = rd32(body + 1), goal = rd32(body + 5);
        move_object(mover, (int)rd32(body + 13), (int)rd32(body + 17), (int)rd32(body + 21));
        /* A mob RUNNING AT US (or at our summon): the earliest sign of aggro the server gives -- a
         * social mob that joins in when we hit its neighbour shows up here, seconds before its
         * first hit. Recorded as a CHASE, not a hit (the brain keeps them apart). Our own moves and
         * our summon following us are not chases. */
        if (g_vitals.have && mover != g_vitals.obj_id && mover != g_pet.obj
            && (goal == g_vitals.obj_id || (g_pet.obj && goal == g_pet.obj)))
            record_aggro(mover, goal, L2CHILL_AGGRO_CHASE);
    }
    /* BuyList, SellList and NpcHtmlMessage all put a window on screen with somewhere to type --
     * a quantity, or a field in a dialog. This is the case the letter heuristic cannot reach,
     * because a quantity is typed with no letters in it at all, and it is the one the owner hit
     * buying soulshots. The server telling us the window exists is not a heuristic. */
    else if (body[0] == 0x11 || body[0] == 0x10 || body[0] == 0x0F) {
        g_modal_at = GetTickCount();
        /* AND NOW WE LOOK INSIDE TWO OF THEM. These have been recognised since the DLL needed to
         * know a window with a typing field was on screen, and their contents were never read. */
        if (body[0] == 0x11)
            parse_shop(body, len, L2CHILL_SHOP_BUY);
        else if (body[0] == 0x10)
            parse_shop(body, len, L2CHILL_SHOP_SELL);
        /* And NpcHtmlMessage is also the page itself, which the panel now draws. The other two
         * still only mark that a window with a typing field is on screen. */
        if (body[0] == 0x0F)
            parse_npc_html(body, len);
    }
    /* THE BRACES ARE LOAD-BEARING and were missing, which cost the shop and the exchange
     * entirely. Without them only forget_character belonged to the `else if`; the other two ran
     * after EVERY inbound packet, so parse_shop filled the block and the very next packet --
     * a movement update, a status tick, anything -- cleared it again. The window the player
     * opened was therefore always empty, which reads as "the shop is still the old one". */
    else if (body[0] == 0x5F || body[0] == 0x13) {
        forget_character("left the world");
        forget_shop();
        forget_multisell();
    }
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        /* A packet handler faulted -- almost always a MythicLand packet whose layout differs
         * from standard Interlude. Skip it, keep the client alive, and log the opcode ONCE so
         * it can be fixed properly (or left disabled if the bot does not need it). */
        static unsigned char l2b_faulted[256];
        if (!l2b_faulted[body[0]]) {
            l2b_faulted[body[0]] = 1;
            log_line("HANDLER FAULT on opcode 0x%02X len=%d -- packet skipped, client kept alive",
                     body[0], len);
        }
    }

    /* THE RADAR, ON A CLOCK RATHER THAN ON A PACKET. Everything else here publishes when the
     * thing it describes changes, which is right for a roster and wrong for this: positions
     * change on every movement packet, and there are hundreds a second in a busy place. A full
     * sweep of the caches per packet would be the most expensive thing in this file.
     *
     * TEN TIMES A SECOND, RAISED FROM FOUR. The original reasoning -- that four is faster than
     * anything on a radar needs to be read -- was about the READER and forgot the writer: four
     * sweeps a second is four discrete jumps a second for every dot on it, which is what a
     * player sees as a stuttering radar rather than a slow one. The page now ticks at 30Hz and
     * redraws only when the sweep number changes, so the publish rate is the limit again.
     *
     * Still two orders of magnitude below the packet rate, and the check is one comparison per
     * packet. The sweep itself is a scan of the caches, which is why this is on a clock at all. */
    {
        static unsigned int radar_at;
        const unsigned int now = GetTickCount();
        if (now - radar_at >= 100u) {
            radar_at = now;
            publish_radar();
        }
    }

    /* The first dozen, individually: this is the login sequence, and it should read as a
     * sensible progression rather than noise. */
    if (w->logged < 12) {
        w->logged++;
        log_line("inbound #%u: opcode 0x%02X, %d bytes", w->packets, body[0], len);
    }
    /* L2BOT opcode discovery: dump the first occurrence of each opcode with payload. */
    { static unsigned char l2b_seen[256]; if (!l2b_seen[body[0]]) { int _n=(len<40)?len:40,_j; char _h[130];
      for(_j=0;_j<_n;_j++) wsprintfA(_h+_j*3,"%02X ",body[_j]); _h[_n*3]=0;
      log_line("OPFIRST 0x%02X len=%d : %s", body[0], len, _h); l2b_seen[body[0]]=1; } }


    /* Then a histogram every 500 packets. In sync, a handful of opcodes dominate -- movement,
     * status, npc info. Out of sync, the top five are all singletons and the count of distinct
     * opcodes climbs towards 256. Either is obvious at a glance, which is the point. */
    if ((w->packets % 500u) == 0u) {
        int i, top[3] = { -1, -1, -1 }, distinct = 0;
        for (i = 0; i < 256; i++) {
            if (!w->seen[i])
                continue;
            distinct++;
            if (top[0] < 0 || w->seen[i] > w->seen[top[0]]) { top[2] = top[1]; top[1] = top[0]; top[0] = i; }
            else if (top[1] < 0 || w->seen[i] > w->seen[top[1]]) { top[2] = top[1]; top[1] = i; }
            else if (top[2] < 0 || w->seen[i] > w->seen[top[2]]) { top[2] = i; }
        }
        log_line("inbound %u packets, %d distinct opcodes; top: 0x%02X x%u, 0x%02X x%u, 0x%02X x%u",
                 w->packets, distinct,
                 top[0] < 0 ? 0 : top[0], top[0] < 0 ? 0 : w->seen[top[0]],
                 top[1] < 0 ? 0 : top[1], top[1] < 0 ? 0 : w->seen[top[1]],
                 top[2] < 0 ? 0 : top[2], top[2] < 0 ? 0 : w->seen[top[2]]);
    }
}

/* The server's half of the stream, framed and decrypted continuously.
 *
 * Reading ONE packet at a known point was easy: AuthLogin is the first encrypted thing on the
 * connection, so the key is still in its initial state. Reading the stream means carrying the
 * cipher forward across every packet -- GameCrypt advances key[8..11] by each packet's body
 * size -- and a single missed or mis-sized packet turns everything after it into noise with
 * nothing to announce the fact. Hence the histogram above rather than trust.
 */
static void feed_inbound(struct sock_watch *w, const unsigned char *data, int len)
{
    while (len > 0 && !w->in_dead) {
        int n;

        if (w->skip > 0) {                    /* discarding a packet too large to hold */
            n = (w->skip < len) ? w->skip : len;
            w->skip -= n;
            data += n;
            len -= n;
            continue;
        }

        n = L2_IN_CAP - w->in_len;
        if (n <= 0) {                         /* cannot happen: a full buffer is framed below */
            w->in_dead = 1;
            return;
        }
        if (n > len)
            n = len;
        memcpy(w->in_buf + w->in_len, data, (size_t)n);
        w->in_len += n;
        data += n;
        len -= n;

        for (;;) {
            int plen, body_len;

            if (w->in_len < 2)
                break;
            plen = (int)w->in_buf[0] | ((int)w->in_buf[1] << 8);
            if (plen < 3) {
                log_line("inbound framing lost (length %d); stopping", plen);
                w->in_dead = 1;
                return;
            }
            body_len = plen - 2;

            if (plen > L2_IN_CAP) {
                /* Too big to hold. Advance the cipher by its size anyway and drop the bytes:
                 * declining to READ a packet is fine, losing the counter is not.
                 *
                 * Logged because it is the one path in this reader with no evidence behind it:
                 * a session of farming, dying, trading and teleporting never produced a packet
                 * this large, so if it ever fires we should know rather than infer it. */
                log_line("inbound packet too large to read (%d bytes); skipped, cipher advanced",
                         plen);
                if (w->live)
                    l2_game_advance(w->in_key, body_len);
                w->skip = plen - w->in_len;
                w->in_len = 0;
                break;
            }
            if (w->in_len < plen)
                break;                        /* wait for the rest of it */

            /* L2BOT RAW capture: dump the raw (still-encrypted) body of the first inbound
             * packets so the cipher can be cracked offline against known ground truth. Also
             * marks whether we are still pre-KeyPacket (clear) or already live (encrypted). */
            { static unsigned int l2b_raw = 0;
              if (l2b_raw < 80) { int _n=(body_len<96)?body_len:96,_j; char _h[300];
                for(_j=0;_j<_n;_j++) wsprintfA(_h+_j*3,"%02X ",w->in_buf[2+_j]); _h[_n*3]=0;
                log_line("RAWIN #%u live=%d len=%d : %s", l2b_raw, w->live, body_len, _h);
                l2b_raw++; } }

            if (!w->live) {
                /* Still in the clear. KeyPacket is what turns encryption on -- and it is NOT
                 * itself encrypted and does NOT advance the counter, because the server's first
                 * encrypt() call flips the flag and returns before doing either. */
                if (body_len == 23 && w->in_buf[2] == 0x00) {
                    memcpy(w->key, w->in_buf + 4, 8);
                    memcpy(w->key + 8, L2_KEY_TAIL, 8);
                    memcpy(w->in_key, w->key, 16);
                    w->have_key = 1;
                    w->live = 1;
                    log_line("KeyPacket seen: %02X %02X %02X %02X %02X %02X %02X %02X",
                             w->key[0], w->key[1], w->key[2], w->key[3],
                             w->key[4], w->key[5], w->key[6], w->key[7]);
                }
            } else {
#ifdef MYTHIC_NO_CRYPT
                /* MythicLand sends the game stream UNENCRYPTED. Verified from raw recv() bytes:
                 * the character name, StatusUpdate (HP/MP/CP) and NpcInfo all arrive as standard
                 * Interlude plaintext. Running GameCrypt over a plaintext stream only corrupts
                 * it (the wrong key bleeds through), so parse the bytes exactly as they arrive. */
                on_inbound_packet(w, w->in_buf + 2, body_len);
#else
                l2_game_decrypt(w->in_buf + 2, body_len, w->in_key);
                l2_game_advance(w->in_key, body_len);
                on_inbound_packet(w, w->in_buf + 2, body_len);
#endif
            }

            w->in_len -= plen;
            if (w->in_len > 0)
                memmove(w->in_buf, w->in_buf + plen, (size_t)w->in_len);
        }
    }
}

/* One framed packet from either direction. SelectorThread.java:395 -- 2-byte little-endian
 * length that INCLUDES itself, so the body is length-2 and the cipher covers the body only. */
static void feed_stream(struct sock_watch *w, const unsigned char *data, int len, int outbound)
{
    unsigned char *buf = w->out_buf;
    int *used = &w->out_len;
    int avail;

    (void)outbound;   /* inbound moved to feed_inbound, which never stops */

    /* Outbound bytes are only interesting AFTER the key arrives: ProtocolVersion goes out
     * before KeyPacket comes back, and AuthLogin is the next thing the client sends. */
    if (!w->have_key)
        return;

    avail = L2_STREAM_CAP - *used;
    if (len > avail) {
        /* More than the handshake fits in. This is not the stream we are looking for, or we
         * joined it mid-flight; either way, stop rather than parse rubbish. */
        w->done = 1;
        return;
    }
    memcpy(buf + *used, data, (size_t)len);
    *used += len;

    for (;;) {
        int plen, body_len;
        unsigned char *body;

        if (*used < 2)
            return;
        plen = (int)buf[0] | ((int)buf[1] << 8);
        if (plen < 3 || plen > L2_STREAM_CAP) {
            w->done = 1;                   /* not this protocol */
            return;
        }
        if (*used < plen)
            return;                        /* wait for the rest of it */

        body = buf + 2;
        body_len = plen - 2;

        /* The first packet the client sends after the key arrives is AuthLogin, and it is the
         * only outbound packet this reads: it is encrypted with the key in its INITIAL state,
         * so no counter has to be carried. Hotkey verification later will need the outbound
         * counter too, and that is a deliberate second step. */
        l2_game_decrypt(body, body_len, w->key);
        if (!capture_session(body, body_len))
            log_line("first encrypted packet was not AuthLogin (id %02X, %d bytes)",
                     body[0], body_len);
        w->done = 1;
        return;
    }
}

/* ------------------------------------------------- the client's own cipher key
 *
 * Stage two of putting a packet of our own on the wire, and the design decision that makes the
 * rest small.
 *
 * The obvious route is to OWN the outbound stream: buffer everything the client writes, decrypt
 * it, re-encrypt it under a key we advance ourselves, and send that instead. It works on paper
 * and it drags in the whole of flow control -- partial sends, WSAEWOULDBLOCK, a queue that must
 * drain later, and a client that has been told bytes left when they did not. Every one of those
 * is a way to kill a connection that is otherwise fine.
 *
 * The alternative is far smaller. GameCrypt's key is sixteen bytes in the client's own memory,
 * and the only thing an injected packet breaks is the COUNTER in bytes 8..11 -- the server will
 * have advanced by our packet's size and the client will not have. So: find that array, and when
 * we inject, add our size to it. The client keeps encrypting its own packets correctly, we never
 * rewrite a byte of its stream, and flow control stays entirely the client's business.
 *
 * NOTHING IS WRITTEN HERE. This finds the address and proves it, which is the part that has to
 * be certain before anything is written. The proof is that the value at that address keeps
 * matching the counter we have been tracking independently, over hundreds of packets -- a stale
 * copy or a lookalike would drift immediately, and the inbound key differs from the outbound one
 * only in this same counter, which is exactly how the two are told apart.
 */
/* How many consecutive agreements before the address is trusted enough to write to. A wrong one
 * drifts within a packet or two, so a hundred is not a coincidence -- and it is checked once
 * more immediately before each write regardless. Declared here, beside the counter it governs,
 * because verify_out_key reports against it long before anything is injected. */
#define L2_KEY_TRUST 100u

static unsigned char *g_out_key_addr;      /* the client's outbound GameCrypt key, once found */
static int g_key_scan_done;
static unsigned int g_key_verified;        /* how many times it has matched since */
static int g_key_lost;

/* A guarded read of the counter. The scan below guards a whole region at once, but this one is
 * a single address checked over and over as the stream runs, and the page it sits in can be
 * freed the moment the client tears the connection down. */
static unsigned int safe_counter(const unsigned char *p)
{
    unsigned int v = 0xFFFFFFFFu;
    __try {
        v = (unsigned int)p[8] | ((unsigned int)p[9] << 8) |
            ((unsigned int)p[10] << 16) | ((unsigned int)p[11] << 24);
    } __except (EXCEPTION_EXECUTE_HANDLER) {
        v = 0xFFFFFFFFu;
    }
    return v;
}

static void scan_for_out_key(struct sock_watch *w)
{
    SYSTEM_INFO si;
    unsigned char *addr;
    unsigned int want_out, want_in, regions = 0;
    size_t scanned = 0;
    int hits = 0, out_hits = 0, in_hits = 0;

    if (g_key_scan_done)
        return;
    g_key_scan_done = 1;

    want_out = (unsigned int)w->ob_key[8] | ((unsigned int)w->ob_key[9] << 8) |
               ((unsigned int)w->ob_key[10] << 16) | ((unsigned int)w->ob_key[11] << 24);
    want_in  = (unsigned int)w->in_key[8] | ((unsigned int)w->in_key[9] << 8) |
               ((unsigned int)w->in_key[10] << 16) | ((unsigned int)w->in_key[11] << 24);

    GetSystemInfo(&si);
    addr = (unsigned char *)si.lpMinimumApplicationAddress;

    while (addr < (unsigned char *)si.lpMaximumApplicationAddress) {
        MEMORY_BASIC_INFORMATION mbi;
        unsigned char *p, *end;

        if (!VirtualQuery(addr, &mbi, sizeof(mbi)))
            break;

        /* Committed and WRITABLE, whatever backs it. The first attempt also demanded
         * MEM_PRIVATE and found nothing at all -- which was the filter, not the absence: a key
         * held in a static or a member of a global object lives in an image-backed .data
         * section, and that is MEM_IMAGE. Writability is the real requirement, because the
         * client mutates this array after every packet. */
        if (mbi.State != MEM_COMMIT ||
            (mbi.Protect & (PAGE_GUARD | PAGE_NOACCESS)) ||
            !(mbi.Protect & (PAGE_READWRITE | PAGE_WRITECOPY |
                             PAGE_EXECUTE_READWRITE | PAGE_EXECUTE_WRITECOPY))) {
            addr = (unsigned char *)mbi.BaseAddress + mbi.RegionSize;
            continue;
        }

        regions++;
        scanned += mbi.RegionSize;
        p = (unsigned char *)mbi.BaseAddress;
        end = p + mbi.RegionSize - 16;

        /* ONE guard for the whole region, not one per candidate. A committed page can still go
         * away underneath a walk of the entire address space, but paying for a __try at every
         * four-byte step turns a scan into a stall on the game's network thread. A fault here
         * abandons the region and moves on, which is the correct response either way.
         *
         * The first-byte test before the compare matters for the same reason: at four-byte
         * strides across a couple of hundred megabytes this loop runs tens of millions of
         * times, and all but a handful fail on that one byte. */
        __try {
            for (; p < end; p += 4) {      /* aligned: the client allocated this, not us */
                unsigned int c;
                if (p[0] != w->key[0] || memcmp(p, w->key, 8) != 0)
                    continue;              /* the eight bytes KeyPacket gave us */
                hits++;
                c = (unsigned int)p[8] | ((unsigned int)p[9] << 8) |
                    ((unsigned int)p[10] << 16) | ((unsigned int)p[11] << 24);
                if (c == want_out) {
                    out_hits++;
                    if (!g_out_key_addr)
                        g_out_key_addr = p;
                } else if (c == want_in) {
                    in_hits++;
                }
            }
        } __except (EXCEPTION_EXECUTE_HANDLER) {
            /* the region went away mid-walk; the next one is unaffected */
        }
        addr = (unsigned char *)mbi.BaseAddress + mbi.RegionSize;
    }

    log_line("cipher key scan: %u regions, %u KB searched; %d copies of the handshake key; "
             "%d match the OUTBOUND counter, %d the inbound. %s",
             regions, (unsigned int)(scanned / 1024), hits, out_hits, in_hits,
             g_out_key_addr ? "watching the outbound one from here"
                            : "none usable -- see the note above the scan");
}

/* Does the address still hold the key we think it does?
 *
 * Called as the stream runs. A lookalike, or a stale copy the client no longer uses, drifts
 * away from our independently-tracked counter within a packet or two; the live key tracks it
 * forever. This is the whole proof, and it costs one comparison. */
static void verify_out_key(struct sock_watch *w)
{
    unsigned int mine, theirs;

    if (!g_out_key_addr || g_key_lost)
        return;

    mine = (unsigned int)w->ob_key[8] | ((unsigned int)w->ob_key[9] << 8) |
           ((unsigned int)w->ob_key[10] << 16) | ((unsigned int)w->ob_key[11] << 24);
    theirs = safe_counter(g_out_key_addr);

    if (mine == theirs) {
        g_key_verified++;
        /* The first match is logged on its own, then every hundred. Reading a silent log as
         * success is the mistake this project has already paid for once: "nothing went wrong"
         * and "nothing ran" look identical, and only one of them means the address is real. */
        if (g_key_verified == 1u || (g_key_verified % 100u) == 0u)
            log_line("cipher key tracking: %u consecutive matches (counter %u)%s",
                     g_key_verified, mine,
                     g_key_verified >= L2_KEY_TRUST ? " -- trusted" : "");
        return;
    }

    /* One mismatch is enough. Either it was never the key, or the client keeps more than one
     * and swapped them -- both mean it is not safe to write to, and saying so once is worth
     * more than a stream of them. */
    log_line("cipher key STOPPED tracking after %u checks (ours %u, theirs %u); "
             "not writing to it", g_key_verified, mine, theirs);
    g_key_lost = 1;
    g_out_key_addr = NULL;
}

/* The CLIENT's half of the stream, framed and decrypted continuously.
 *
 * This is the mirror of feed_inbound, and it exists for one reason: a packet of our own cannot
 * be put on the wire without knowing the key the server expects next, and that key is the
 * initial one advanced by the size of every body the client has sent. There is no way to ask
 * for it and no way to recover it after a miss -- it has to be carried from the first packet.
 *
 * NOTHING IS REWRITTEN HERE. It reads, counts, and proves itself. The histogram every 500
 * packets is the whole point: a stream whose counter is right repeats a small set of client
 * opcodes -- movement, action, say -- while one that has lost it looks uniformly random and the
 * distinct count climbs towards 256. That difference is visible at a glance, and it is the only
 * cheap way to know the arithmetic is right before anything depends on it.
 *
 * Separate buffer and separate key from the handshake reader above, which stops after AuthLogin
 * and must keep doing exactly that: pairing works, and this must not be able to break it. */
static void feed_outbound(struct sock_watch *w, const unsigned char *data, int len)
{
    if (!w->have_key || w->ob_dead)
        return;

    /* The first encrypted packet the client sends is AuthLogin, encrypted with the key in its
     * initial state -- so that is where this starts, and every packet after it advances. */
    if (!w->ob_live) {
        memcpy(w->ob_key, w->key, sizeof(w->ob_key));
        w->ob_live = 1;
    }

    while (len > 0) {
        int n;

        if (w->ob_skip > 0) {                 /* discarding a packet too large to hold */
            n = (w->ob_skip < len) ? w->ob_skip : len;
            w->ob_skip -= n;
            data += n;
            len -= n;
            continue;
        }

        n = L2_OB_CAP - w->ob_len;
        if (n <= 0) {
            w->ob_dead = 1;
            return;
        }
        if (n > len)
            n = len;
        memcpy(w->ob_buf + w->ob_len, data, (size_t)n);
        w->ob_len += n;
        data += n;
        len -= n;

        for (;;) {
            int plen, body_len;

            if (w->ob_len < 2)
                break;
            plen = (int)w->ob_buf[0] | ((int)w->ob_buf[1] << 8);
            if (plen < 3) {
                log_line("outbound framing lost (length %d); stopping the watcher", plen);
                w->ob_dead = 1;
                return;
            }
            body_len = plen - 2;

            if (plen > L2_OB_CAP) {
                /* Advance by its size and drop the bytes: declining to READ a packet is fine,
                 * losing the counter is not. */
                log_line("outbound packet too large to read (%d bytes); counter advanced", plen);
                l2_game_advance(w->ob_key, body_len);
                w->ob_skip = plen - w->ob_len;
                w->ob_len = 0;
                break;
            }
            if (w->ob_len < plen)
                break;                        /* wait for the rest of it */

            /* PROVE THE ROUND TRIP, on real traffic, without touching it.
             *
             * Owning the outbound stream means re-encrypting the client's own packets under a
             * key we advance ourselves. Before anything is injected the two keys are identical,
             * so a correct re-encryption must reproduce the client's bytes EXACTLY -- and that
             * is checkable now, against every packet it sends, while still sending the client's
             * originals. It costs one compare and it is the only way to know the crypto path is
             * right before a connection depends on it.
             *
             * The memory route did not get this. It proved the address tracked and assumed the
             * client read it back; the assumption was wrong and the cost was a broken client.
             * This proves the thing it actually needs. */
            if (body_len > 0 && body_len <= 512) {
                unsigned char before[512], after[512];
                memcpy(before, w->ob_buf + 2, (size_t)body_len);
                l2_game_decrypt(w->ob_buf + 2, body_len, w->ob_key);
                memcpy(after, w->ob_buf + 2, (size_t)body_len);
                l2_game_encrypt(after, body_len, w->ob_key);
                if (memcmp(after, before, (size_t)body_len) == 0) {
                    w->ob_verified++;
                } else {
                    w->ob_mismatch++;
                    if (w->ob_mismatch == 1u)
                        log_line("re-encryption MISMATCH on a %d byte packet (opcode 0x%02X); "
                                 "the stream could not be owned safely", body_len, w->ob_buf[2]);
                }
            } else {
                l2_game_decrypt(w->ob_buf + 2, body_len, w->ob_key);
            }
            l2_game_advance(w->ob_key, body_len);

            /* Did the last thing we typed become the packet we meant, or a chat message? */
            if (body_len >= 1 && g_synth_watch_until) {
                const unsigned char op = w->ob_buf[2];
                if (GetTickCount() > g_synth_watch_until) {
                    log_line("after typing %s: nothing recognisable was sent", g_synth_what);
                    g_synth_watch_until = 0;
                } else if (op == 0x2F) {
                    log_line("after typing %s: the client sent RequestMagicSkillUse -- it worked",
                             g_synth_what);
                    g_synth_watch_until = 0;
                } else if (op == 0x38) {
                    log_line("after typing %s: the client sent Say2 -- it went to CHAT instead",
                             g_synth_what);
                    g_synth_watch_until = 0;
                }
            }

            if (body_len >= 1) {
                w->ob_packets++;
                w->ob_seen[w->ob_buf[2]]++;

                /* AFTER our own advance above, which is the only moment the two are meant to
                 * agree: the client advances its key as it encrypts, before send() is called,
                 * so by the time we have advanced ours both describe the NEXT packet.
                 *
                 * Scanned at 40 packets rather than at the first, so the counter is a large
                 * distinctive number rather than a small one that half the heap matches by
                 * accident. */
                if (w->ob_packets == 40u)
                    scan_for_out_key(w);
                else if (w->ob_packets > 40u)
                    verify_out_key(w);

                /* The re-encryption verdict, reported EARLY and then with the histogram.
                 *
                 * At 500 packets it took several minutes of active play to say anything, and a
                 * quiet session said nothing at all -- which is indistinguishable from the check
                 * not running. A hundred packets is already decisive: the round trip is exact on
                 * every one or it is not. */
                if (w->ob_packets == 100u)
                    log_line("re-encryption check: exact on %u packets, wrong on %u%s",
                             w->ob_verified, w->ob_mismatch,
                             w->ob_mismatch ? "" : " -- the stream can be owned safely");

                if ((w->ob_packets % 500u) == 0u) {
                    int i, top[3] = { -1, -1, -1 }, distinct = 0;
                    for (i = 0; i < 256; i++) {
                        if (!w->ob_seen[i])
                            continue;
                        distinct++;
                        if (top[0] < 0 || w->ob_seen[i] > w->ob_seen[top[0]]) {
                            top[2] = top[1]; top[1] = top[0]; top[0] = i;
                        } else if (top[1] < 0 || w->ob_seen[i] > w->ob_seen[top[1]]) {
                            top[2] = top[1]; top[1] = i;
                        } else if (top[2] < 0 || w->ob_seen[i] > w->ob_seen[top[2]]) {
                            top[2] = i;
                        }
                    }
                    log_line("outbound %u packets, %d distinct opcodes; top: 0x%02X x%u, "
                             "0x%02X x%u, 0x%02X x%u; re-encryption exact on %u, wrong on %u",
                             w->ob_packets, distinct,
                             top[0], top[0] >= 0 ? w->ob_seen[top[0]] : 0,
                             top[1], top[1] >= 0 ? w->ob_seen[top[1]] : 0,
                             top[2], top[2] >= 0 ? w->ob_seen[top[2]] : 0,
                             w->ob_verified, w->ob_mismatch);
                }
            }

            memmove(w->ob_buf, w->ob_buf + plen, (size_t)(w->ob_len - plen));
            w->ob_len -= plen;
        }
    }
}

/* The bridge lives below the socket hooks because it needs real_send; the hooks need it in
 * turn, so its entry points are declared here. */
static void bridge_send(struct sock_watch *w, SOCKET s, const unsigned char *data, int len);
static void bridge_flush(struct sock_watch *w, SOCKET s);
static void bridge_pump(struct sock_watch *w, SOCKET s);

typedef int (WSAAPI *PFN_recv)(SOCKET, char *, int, int);
typedef int (WSAAPI *PFN_send)(SOCKET, const char *, int, int);
static PFN_recv real_recv;
static PFN_send real_send;

static int WSAAPI my_recv(SOCKET s, char *buf, int len, int flags)
{
    const int rc = real_recv(s, buf, len, flags);
    const int saved_error = WSAGetLastError();   /* invisible, as with connect() */
    struct sock_watch *w;

    /* Every inbound byte, for the whole session -- not just until the key is found. This is
     * the stream the HUD is built on. */
    if ((w = find_watch(s)) != NULL) {
        if (rc > 0 && !w->in_dead)
            feed_inbound(w, (const unsigned char *)buf, rc);
        /* Ours goes out here as readily as on send, and for a reason worth stating: a player
         * standing still sends nothing, and a cast queued in that moment would wait for them to
         * move. The server, meanwhile, never stops talking. */
        bridge_pump(w, s);
    }

    WSASetLastError(saved_error);
    return rc;
}

/* --------------------------------------------------------------- injection
 *
 * A packet of our own, handed to the bridge. Nothing here touches the client: the bridge
 * re-encrypts everything the client sends afterwards, so inserting a packet is invisible to it.
 *
 * The first attempt DID touch the client -- it found GameCrypt's key in memory and corrected
 * the counter after injecting. That evidence proved the address TRACKED the counter and assumed
 * the client read it back when encrypting. The assumption was wrong and the cost was a client
 * that had to be restarted. The lesson worth keeping is not that memory writes are risky, but
 * that the measurement confirmed a claim next to the one being relied on.
 */
/* ON. The crypto was proven before this was written -- a hundred packets out of a hundred
 * re-encrypted to exactly what the client produced -- and the buffering was then proven by a
 * full session through it: teleports, combat, a shop and NPC dialogs, with nothing queued and
 * no fallback. Declared here because the injection helpers below need it; its reasoning lives
 * with the bridge itself. */
static int g_bridge_enabled = 1;

/* 64 was enough while every packet here was an opcode and a handful of fixed fields. A macro is
 * not: RequestMakeMacro carries three strings, then a nine-byte record per line, and twelve lines
 * of it runs past 200. Raised rather than special-cased, because a builder that overruns this
 * writes into whatever follows it in the data segment and the symptom is somewhere else entirely.
 * bridge_inject bounds the copy against its own buffer, so the only limit that matters is here. */
/* 512, RAISED FROM 256 when the crest arrived. Everything else this sends is a handful of numbers
 * and at most a name -- the longest was a 100-character chat line at 213 bytes. A crest is 256
 * bytes of image and the frame, opcode and length around it need seven more, so the old buffer was
 * seven bytes short of the one packet that has no smaller form. Doubled rather than raised to 263,
 * because a bound chosen to fit exactly one caller is a bound the next caller has to raise again. */
static unsigned char g_inject[512];
static int g_inject_len;                  /* framed bytes waiting; 0 when there is nothing */
static int g_bridge_live;                 /* the bridge is carrying a connection right now */
static SOCKET g_bridge_sock = INVALID_SOCKET;
static CRITICAL_SECTION g_bridge_cs;
static int g_bridge_cs_ready;             /* set at DLL_PROCESS_ATTACH (it never was: the lock was a no-op) */
static int g_client_partial;              /* the client's last send was SHORT: it owes the tail of a
                                           * packet, and nothing of ours may go on the wire before it */
static int g_inject_sent;                 /* bytes of the queued packet already on the wire (a short write) */

static void bridge_lock(void);
static void bridge_unlock(void);

static void bridge_reset(const char *why)
{
    bridge_lock();
    if (g_bridge_live || g_inject_len)
        log_line("bridge reset (%s)%s", why, g_inject_len ? " -- a queued packet dropped" : "");
    g_bridge_live = 0;
    g_bridge_sock = INVALID_SOCKET;
    g_inject_len = 0;
    g_inject_sent = 0;
    g_client_partial = 0;
    bridge_unlock();
}

/* Push whatever is queued NOW, from whichever thread has something to say.
 *
 * The queue used to drain only when the client called send or recv, and neither happens on a
 * clock: a player standing still sends a position update about once a second, and the client's
 * recv blocks until the server has something to say. So a cast could sit in the queue for
 * seconds -- which is exactly the delay measured against the game's own bar, and no amount of
 * shortening the path above it would have helped.
 *
 * That means touching the bridge from the render thread and the window thread as well as the
 * network one, so the buffers are now behind a lock. It is held across real_send, which is
 * safe because the socket is non-blocking -- it returns immediately whether it accepted the
 * bytes or not, and a short write leaves the remainder queued for the next opportunity. */

static int can_inject(void)
{
    return g_bridge_enabled && g_bridge_live;
}

/* Queue Action (0x04): D objectId, D x, D y, D z, C actionId.
 *
 * This is what the client sends when you click something in the world, and targeting yourself
 * is clicking on yourself -- so it replaces "/target <name>" with the packet a click produces.
 * Better in three ways beyond speed: no chat line to be open or closed, no name to be ambiguous
 * between two players called the same thing, and an object id that means exactly one thing.
 *
 * The origin is the click's position and the server does not use it for a simple action, so
 * zero is honest -- we did not click anywhere. */
static int queue_action(unsigned int obj_id)
{
    const int body = 18;
    const int framed = body + 2;
    int i;

    if (!obj_id || g_inject_len)
        return 0;

    g_inject[0] = (unsigned char)(framed & 0xFF);
    g_inject[1] = (unsigned char)((framed >> 8) & 0xFF);
    g_inject[2] = 0x04;
    g_inject[3] = (unsigned char)(obj_id & 0xFF);
    g_inject[4] = (unsigned char)((obj_id >> 8) & 0xFF);
    g_inject[5] = (unsigned char)((obj_id >> 16) & 0xFF);
    g_inject[6] = (unsigned char)((obj_id >> 24) & 0xFF);
    for (i = 7; i < 19; i++)
        g_inject[i] = 0;              /* origin x, y, z -- unused for a simple action */
    g_inject[19] = 0;                 /* 0 = simple click, 1 = shift click */
    g_inject_len = framed;
    return 1;
}

/* Queue UseItem (0x14): D objectId. Equipping and using are the same packet in this protocol --
 * the server decides which it is from the item, which is why the panel does not have to. */
/* Queue RequestAutoSoulShot: C 0xD0, H 0x0005, D itemId, D type (1 on, 0 off).
 *
 * THE SAME PACKET THE GAME'S OWN BAR SENDS. Right-clicking a shot in the client's action bar
 * does exactly this -- the server then keeps the character charged on its own, wherever it is,
 * and remembers it across a relog. That is why our bar cannot do this with UseItem: UseItem
 * drinks one shot, once. Automatic is a STATE the server holds, and this is the packet that
 * sets it.
 *
 * 0xD0 is an extended opcode: the second short selects which of its family this is, and 5 is
 * RequestAutoSoulShot in L2GamePacketHandler. The ITEM id, not an object id -- the server keys
 * the state on the kind of shot, which is also why it survives the stack being replaced.
 */
static int queue_auto_shot(unsigned int item_id, int on)
{
#ifdef MYTHIC_NO_CRYPT
    /* INTERLUDE: RequestAutoSoulShot is the plain opcode 0xCF {D itemId, D type}. The 0xD0/0x05
     * form below belongs to a later chronicle -- on Interlude 0xD0:0x05 is RequestWriteHeroWords,
     * which the server silently ignored, so fishing/soul shots never switched on (2026-09-10). */
    if (!item_id)
        return 0;
    g_inject[2] = 0xCF;
    inject_d(3, item_id);
    inject_d(7, on ? 1u : 0u);
    return inject_done(9 + 2);
#else
    const int body = 11;                /* 1 opcode + 2 sub + 4 itemId + 4 type */
    const int framed = body + 2;

    if (!item_id)
        return 0;

    g_inject[0] = (unsigned char)(framed & 0xFF);
    g_inject[1] = (unsigned char)((framed >> 8) & 0xFF);
    g_inject[2] = 0xD0;
    g_inject[3] = 0x05;
    g_inject[4] = 0x00;
    g_inject[5] = (unsigned char)(item_id & 0xFF);
    g_inject[6] = (unsigned char)((item_id >> 8) & 0xFF);
    g_inject[7] = (unsigned char)((item_id >> 16) & 0xFF);
    g_inject[8] = (unsigned char)((item_id >> 24) & 0xFF);
    g_inject[9] = (unsigned char)(on ? 1 : 0);
    g_inject[10] = 0;
    g_inject[11] = 0;
    g_inject[12] = 0;
    g_inject_len = framed;
    return 1;
#endif
}

static int queue_use_item(unsigned int obj_id)
{
    /* Interlude RequestUseItem is {C opcode, D objectId, D ctrlPressed} -- the ctrlPressed D was
     * MISSING, so the server read past our 4-bytes-short packet and dropped the request (the item
     * used by hand worked; the injected one did not). Same shape as queue_use_skill's ctrl field. */
    const int body = 9;                 /* opcode(1) + objectId(4) + ctrlPressed(4) */
    const int framed = body + 2;

    if (!obj_id)
        return 0;

    g_inject[0] = (unsigned char)(framed & 0xFF);
    g_inject[1] = (unsigned char)((framed >> 8) & 0xFF);
    g_inject[2] = 0x14;
    g_inject[3] = (unsigned char)(obj_id & 0xFF);
    g_inject[4] = (unsigned char)((obj_id >> 8) & 0xFF);
    g_inject[5] = (unsigned char)((obj_id >> 16) & 0xFF);
    g_inject[6] = (unsigned char)((obj_id >> 24) & 0xFF);
    g_inject[7] = 0;                     /* ctrlPressed = 0 (D) */
    g_inject[8] = 0;
    g_inject[9] = 0;
    g_inject[10] = 0;
    g_inject_len = framed;
    return 1;
}

/* Queue RequestMagicSkillUse (0x2f): D skillId, D ctrlPressed, C shiftPressed. */
static int queue_use_skill(unsigned int skill_id)
{
    const int body = 10;
    const int framed = body + 2;

    /* A queued packet is REPLACED rather than treated as a refusal. Refusing meant falling
     * back to typing, and typing while the bridge is available is strictly worse in every case
     * -- it is slower, it depends on the chat line, and if the player was mid-sentence it
     * appends to what they wrote. When two clicks land close together the second is the one
     * they meant; when they land far apart the queue is already empty. */
    if (!skill_id)
        return 0;

    g_inject[0] = (unsigned char)(framed & 0xFF);
    g_inject[1] = (unsigned char)((framed >> 8) & 0xFF);
    g_inject[2] = 0x2F;
    g_inject[3] = (unsigned char)(skill_id & 0xFF);
    g_inject[4] = (unsigned char)((skill_id >> 8) & 0xFF);
    g_inject[5] = (unsigned char)((skill_id >> 16) & 0xFF);
    g_inject[6] = (unsigned char)((skill_id >> 24) & 0xFF);
    g_inject[7] = 0; g_inject[8] = 0; g_inject[9] = 0; g_inject[10] = 0;   /* ctrl pressed */
    g_inject[11] = 0;                                                      /* shift pressed */
    g_inject_len = framed;
    return 1;
}

/* Little-endian D at `at`. The builders above spell every shift out one byte at a time, which
 * is fine for a packet with one field and stops being fine for one with four. */
static void inject_d(int at, unsigned int v)
{
    g_inject[at]     = (unsigned char)(v & 0xFF);
    g_inject[at + 1] = (unsigned char)((v >> 8) & 0xFF);
    g_inject[at + 2] = (unsigned char)((v >> 16) & 0xFF);
    g_inject[at + 3] = (unsigned char)((v >> 24) & 0xFF);
}

/* One of the L2CHILL_DO_ codes into whichever packet that action actually is.
 *
 * FOUR DIFFERENT PACKETS, which is the reason the codes are ours rather than the server's action
 * ids. RequestActionUse carries sit, run, mount and the pet commands; attacking is its own
 * packet; cancelling a target is a third; socials are a fourth. A page that had to know which
 * was which would be a page that breaks when the protocol does.
 *
 * ATTACK NEEDS A TARGET and says so by returning 0 rather than sending an attack on object 0 --
 * the server would answer ActionFailed and the player would see a bar key that silently does
 * nothing. The caller logs the refusal.
 */
/* A readS field: UTF-16LE and a two-byte NUL, at `at`. Returns the offset after it, or 0 if the
 * name will not fit -- 64 bytes is the whole inject buffer and a 16-character name is the most
 * this game allows, so the bound is a guard against a corrupted cache rather than a real limit. */
static int inject_s(int at, const char *name)
{
    int i;

    for (i = 0; name[i]; i++) {
        /* 32, not 16. Sixteen was the bound when every caller was writing a CHARACTER name, which
         * this game caps there. A macro name is the first string here that is not one, and the
         * server allows a longer one; the buffer check beside it is the bound that actually
         * protects anything. */
        if (i >= 32 || at + i * 2 + 4 > (int)sizeof(g_inject))
            return 0;
        g_inject[at + i * 2] = (unsigned char)name[i];
        g_inject[at + i * 2 + 1] = 0;
    }
    g_inject[at + i * 2] = 0;
    g_inject[at + i * 2 + 1] = 0;
    return at + i * 2 + 2;
}

/* inject_s, for text that is UTF-8 rather than ASCII, and longer than a name.
 *
 * TWO REASONS IT IS NOT inject_s WITH A BIGGER BOUND. The obvious one: that function zero-extends
 * each byte into a UTF-16 unit, which is right for ASCII and silently wrong for anything above
 * 0x7F -- a two-byte UTF-8 sequence would go out as two mojibake characters. The other is the
 * bound itself: 32 is a name, and lifting it there would lift it for every caller, including the
 * ones sending names to a server that caps them at 16.
 *
 * `max_chars` is counted in CHARACTERS, because that is what the server's own limit is counted
 * in. Malformed input is refused rather than patched: a truncated sequence at the end of the
 * buffer means the text is not what we think it is, and this is about to be said as the player.
 */
static int inject_s_u8(int at, const char *u8, int max_chars)
{
    int i = 0, chars = 0;

    while (u8[i]) {
        const unsigned char c = (unsigned char)u8[i];
        unsigned int cp;
        int seq;

        if (c < 0x80u)      { cp = c; seq = 1; }
        else if ((c & 0xE0u) == 0xC0u) { cp = c & 0x1Fu; seq = 2; }
        else if ((c & 0xF0u) == 0xE0u) { cp = c & 0x0Fu; seq = 3; }
        else return 0;                          /* a continuation byte first, or a 4-byte start */

        {
            int k;
            for (k = 1; k < seq; k++) {
                const unsigned char cc = (unsigned char)u8[i + k];
                if ((cc & 0xC0u) != 0x80u)
                    return 0;                   /* truncated or malformed */
                cp = (cp << 6) | (cc & 0x3Fu);
            }
        }
        i += seq;

        if (chars >= max_chars || at + chars * 2 + 4 > (int)sizeof(g_inject))
            return 0;
        if (cp < 0x20u || cp > 0xFFFFu)
            return 0;                           /* no control characters; nothing outside the BMP */
        g_inject[at + chars * 2]     = (unsigned char)(cp & 0xFFu);
        g_inject[at + chars * 2 + 1] = (unsigned char)((cp >> 8) & 0xFFu);
        chars++;
    }
    g_inject[at + chars * 2] = 0;
    g_inject[at + chars * 2 + 1] = 0;
    return at + chars * 2 + 2;
}

/* Finish a packet: write the mmocore length prefix and hand it to the bridge. */
/* `framed` is the TOTAL byte count including the two-byte length prefix, which is also the next
 * free offset in the buffer -- queue_use_item writes indices 0..6 and declares 7. Both callers
 * that compute it from a running offset had `at - 1 + 2` here, one byte too many, which declares
 * a packet longer than it is and leaves the server reading the next one from the wrong place. */
static int inject_done(int framed)
{
    g_inject[0] = (unsigned char)(framed & 0xFF);
    g_inject[1] = (unsigned char)((framed >> 8) & 0xFF);
    g_inject_len = framed;
    return 1;
}

/* One opcode, an optional single D, and an optional 0xd0 sub-opcode.
 *
 * `arg` is an int and not an unsigned so that -1 can mean "no field at all" -- the difference
 * between RequestWithDrawalParty, which reads nothing, and RequestAnswerJoinParty, which reads a
 * D it will compare against 1. Sending a spurious four bytes to the first would leave the stream
 * four bytes ahead of where the server expects it, which corrupts every packet after it rather
 * than failing here. */
static int simple_packet(unsigned int opcode, int arg, unsigned int sub)
{
    int at = 3;

    g_inject[2] = (unsigned char)opcode;
    if (opcode == 0xD0) {
        g_inject[3] = (unsigned char)(sub & 0xFF);
        g_inject[4] = (unsigned char)((sub >> 8) & 0xFF);
        at = 5;
    }
    if (arg >= 0) {
        inject_d(at, (unsigned int)arg);
        at += 4;
    }
    return inject_done(at);
}

/* One opcode and one D that is a real value rather than a flag. */
static int simple_packet_d(unsigned int opcode, unsigned int value)
{
    g_inject[2] = (unsigned char)opcode;
    inject_d(3, value);
    return inject_done(5 + 2);
}

/* RequestDuelAnswerStart: D partyDuel, D unknown, D response. Its own builder because it is the
 * only one of the answer packets that reads three fields instead of one. */
static int duel_answer(void)
{
    g_inject[2] = 0xD0;
    g_inject[3] = 0x28;
    g_inject[4] = 0x00;
    inject_d(5, 0);                     /* not a party duel */
    inject_d(9, 0);
    inject_d(13, 1);                    /* accept */
    return inject_done(15 + 2);
}

/* A packet naming the CURRENT TARGET, with an optional trailing D.
 *
 * `tail` covers the two that carry something after the name: RequestJoinParty's item
 * distribution and RequestDuelStart's party-duel flag. Both are sent as 0 -- "finders keepers"
 * and "not a party duel" -- which are the defaults the client itself uses.
 *
 * Returns 0 when nothing suitable is targeted, and that refusal is the point: the alternative is
 * a packet naming the empty string, which the server looks up, fails to find, and answers with a
 * message about the wrong thing entirely. */
static int name_packet(unsigned int opcode, unsigned int sub, int tail)
{
    const char *name = target_player_name();
    int at;

    if (!name)
        return 0;

    g_inject[2] = (unsigned char)opcode;
    at = 3;
    if (opcode == 0xD0) {
        g_inject[3] = (unsigned char)(sub & 0xFF);
        g_inject[4] = (unsigned char)((sub >> 8) & 0xFF);
        at = 5;
    }
    at = inject_s(at, name);
    if (!at)
        return 0;
    if (tail) {
        inject_d(at, 0);
        at += 4;
    }
    return inject_done(at);
}

/* The summon casts one of its own skills: RequestActionUse (0x45) with an id the page took from
 * the summon's npc template.
 *
 * The bound is a sanity check, not a whitelist. The server looks the skill up in that summon's
 * own template and returns silently when it is not there, so an id the summon does not own is
 * inert -- and the page cannot know better than the server which those are.
 */
static int queue_pet_skill(unsigned int action_id)
{
    /* Bound is a sanity check, not a whitelist (see above): MythicLand's summon skill ids run
     * well past the old 1100 -- 'master recharge' is 4025 -- so allow any real skill id and let
     * the server ignore an id the summon does not own. */
    if (!action_id || action_id > 60000u)
        return 0;
    g_inject[2] = 0x45;
    inject_d(3, action_id);
    inject_d(7, 0);                     /* ctrl */
    g_inject[11] = 0;                   /* shift */
    return inject_done(10 + 2);
}

/* One item across the line between the character's bag and the pet's.
 *
 * TWO PACKETS THAT ARE ALMOST THE SAME AND NOT QUITE. RequestGiveItemToPet (0x8b) reads D object,
 * D amount. RequestGetItemFromPet (0x8c) reads those and then a THIRD D the server stores in a
 * field it never looks at -- "= 0 for most trades", says the comment on it. Sending the give
 * shape for a take would leave the server four bytes short at the end of its own read and the
 * stream aligned wrong for every packet after it, which fails nowhere near here.
 *
 * THE OBJECT ID, NOT THE ITEM ID. Everything else the page binds is bound by item id on purpose,
 * because an object id is handed out per session and a bind stored against one is dead after a
 * relog. This is the opposite case: nothing is stored, the transfer happens now, and "which of
 * my two identical swords" is a question only the object id answers.
 *
 * There is no check here that the item is really in the bag this direction implies. The server
 * looks it up in the right inventory and returns silently when it is not there -- and this side
 * cannot do better, since the page's copy of both bags is one packet old by definition. */
static int queue_pet_transfer(int give, unsigned int obj_id, unsigned int count)
{
    if (!obj_id || !count || count > 0x7FFFFFFFu)
        return 0;

    g_inject[2] = give ? 0x8B : 0x8C;
    inject_d(3, obj_id);
    inject_d(7, count);
    if (give)
        return inject_done(9 + 2);      /* C opcode, D object, D amount */
    inject_d(11, 0);                    /* the field the server reads and does not use */
    return inject_done(13 + 2);         /* the same, and one D more */
}

/* Put an item on the ground: RequestDropItem (0x12) -- D object, D count, D x, D y, D z.
 *
 * THE POSITION IS OURS TO SUPPLY AND MUST BE THE CHARACTER'S. The server takes the coordinate
 * from the packet and then validates it against where the character actually is, so the only
 * coordinate that both works and is honest is the one we already track for pick-up and the radar.
 * Refused outright when that position is not known yet -- a drop at 0,0,0 is a packet the server
 * rejects, and a rejection that looks like the button doing nothing is worse than a log line.
 *
 * No check here that the item is droppable. Quest items, equipped gear and anything flagged
 * undroppable are all refused server-side with a system message the player can read, and this
 * side's copy of the inventory is one packet old by definition.
 */
static int queue_drop_item(unsigned int obj_id, unsigned int count)
{
    if (!obj_id || !count || count > 0x7FFFFFFFu || !g_vitals.have)
        return 0;

    g_inject[2] = 0x12;
    inject_d(3, obj_id);
    inject_d(7, count);
    inject_d(11, (unsigned int)g_vitals.x);
    inject_d(15, (unsigned int)g_vitals.y);
    inject_d(19, (unsigned int)g_vitals.z);
    return inject_done(21 + 2);         /* C opcode, D object, D count, D x, D y, D z */
}

/* Walk to a point: MoveBackwardToLocation (0x01) -- D targetX, targetY, targetZ,
 * originX, originY, originZ, moveMovement. The panel supplies only the destination X/Y;
 * origin is our tracked position and target Z is our current height (safe-spot moves stay on
 * roughly level ground, and the server re-snaps Z to geodata anyway). Refused until we have a
 * position, like the drop above -- a move from 0,0,0 is a packet the server rejects.
 *
 * moveMovement = 1 (mouse-style) is DELIBERATE: some L2Walker-protection checks kick a
 * character whose move packets always carry 0 (keyboard). 1 is what a real mouse click sends. */
static int queue_move(int tx, int ty)
{
    if (!g_vitals.have)
        return 0;
    g_inject[2] = 0x01;
    inject_d(3,  (unsigned int)tx);            /* target x */
    inject_d(7,  (unsigned int)ty);            /* target y */
    inject_d(11, (unsigned int)g_vitals.z);    /* target z -- our current height */
    inject_d(15, (unsigned int)g_vitals.x);    /* origin x */
    inject_d(19, (unsigned int)g_vitals.y);    /* origin y */
    inject_d(23, (unsigned int)g_vitals.z);    /* origin z */
    inject_d(27, 1u);                          /* moveMovement = 1 (mouse) */
    return inject_done(29 + 2);                /* C opcode + 7 D = 29 body, +2 length */
}

/* Create a macro: RequestMakeMacro (0xc1).
 *
 *     D id        0 for a new one; a real id EDITS that macro in place
 *     S name      the server refuses an empty one
 *     S descr     bounded at 32 characters server-side
 *     S acronym   bounded at 4
 *     C icon
 *     C count
 *     per line: C entry, C type, D d1, C d2, S command
 *
 * SKILL LINES ONLY -- type 1, with the skill id in d1 and an empty command string. The packet can
 * also carry actions (type 3) and typed commands (type 4), and the page has no way to describe
 * either that would not become a second vocabulary to validate on this side. The rule the whole
 * command channel is built on is that the page picks from verbs the client already implements
 * rather than describing new ones, and a free-text macro line is exactly the thing that rule
 * exists to prevent: it is typed into the game AS THE PLAYER.
 *
 * `entry` is 1-based. The server stores it and the client's own window orders by it; a zero-based
 * one produces a macro whose first line is missing from the client's display and present on the
 * server, which is the kind of disagreement nobody thinks to look for.
 *
 * The name is written as-is; the host has already reduced it to the same character set
 * do_use_skill accepts, and the server bounds the length again.
 */
static int macro_text_ok(const char *s)
{
    int i;

    /* A typed line is the only text the page supplies that reaches the game AS THE PLAYER, so
     * the rules are the strict ones do_use_skill already uses, plus a required leading slash.
     * The slash is what makes it a COMMAND rather than a sentence: without it the line would be
     * said out loud in whatever channel the player last used. */
    if (!s || s[0] != '/')
        return 0;
    for (i = 1; s[i]; i++) {
        const char c = s[i];
        const int ok = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                       (c >= '0' && c <= '9') || c == ' ' || c == 0x27 ||
                       c == '-' || c == '.' || c == '_';
        if (!ok || i >= 32)
            return 0;
    }
    return i > 1;
}

static int queue_make_macro(unsigned int id, const char *name,
                            const struct l2chill_macro_line *lines, unsigned int n)
{
    unsigned int i;
    int at;

    if (!name || !name[0] || !n || n > L2CHILL_MACRO_MAKE_MAX)
        return 0;
    /* Every line is checked BEFORE a byte is written. A packet half-built and then abandoned
     * leaves g_inject holding a prefix that the next builder would append to. */
    for (i = 0; i < n; i++) {
        if (lines[i].type == 1 || lines[i].type == 3) {
            if (!lines[i].d1)
                return 0;
        } else if (lines[i].type == 4) {
            if (!macro_text_ok(lines[i].text))
                return 0;
        } else {
            return 0;
        }
    }

    g_inject[2] = 0xC1;
    /* 0 CREATES, a real id EDITS THAT MACRO IN PLACE -- the server replaces the one it already
     * has rather than adding a second. That is what makes editing possible at all without a
     * delete-then-create, which would lose the macro's position in the player's list and any bar
     * slot bound to its id. */
    inject_d(3, id);
    at = inject_s(7, name);
    if (!at)
        return 0;
    at = inject_s(at, "");              /* no description */
    if (!at)
        return 0;
    at = inject_s(at, "");              /* no acronym */
    if (!at)
        return 0;
    g_inject[at++] = 0;                 /* icon */
    g_inject[at++] = (unsigned char)n;

    for (i = 0; i < n; i++) {
        const char *text = (lines[i].type == 4) ? lines[i].text : "";
        if (at + 9 + (int)(lstrlenA(text) * 2) > (int)sizeof(g_inject))
            return 0;
        g_inject[at++] = (unsigned char)(i + 1);   /* entry, 1-based */
        g_inject[at++] = (unsigned char)lines[i].type;
        inject_d(at, lines[i].d1);
        at += 4;
        g_inject[at++] = 0;                        /* d2 */
        /* An EMPTY writeS is the two-byte terminator and nothing else. Spelling it out as four
         * zero bytes -- which is what an empty int looks like, and what the grp files actually
         * use -- would leave the server two bytes ahead, reading the next line's entry and type
         * out of the middle of this one. */
        at = inject_s(at, text);
        if (!at)
            return 0;
    }
    return inject_done(at);
}

/* The clan commands that name somebody: declare and end a war, retitle a member, change a
 * member's rank.
 *
 * All four identify their subject with a writeS and this server offers no object-id form, which
 * is why they take a name at all. The existing name_packet helper could not serve them: it reads
 * the CURRENT TARGET's name, and a clan roster is a list of people who are mostly not standing
 * in front of you.
 *
 * THE NAME IS NOT VALIDATED HERE beyond fitting. It came from the roster the server itself sent
 * us, or from a clan name the player typed and the host filtered to the same set every other
 * string on this channel uses. A name the server does not know is answered with a system message,
 * which is what typing it by hand gets too.
 */
static int queue_pledge(unsigned int verb, const char *name, const char *extra)
{
    int at;

    /* THE ONE VERB WITH NO SUBJECT. Every other command here acts on somebody named, so the guard
     * used to sit above the switch; the grade list is a question about the CLAN and takes no
     * payload at all, and letting it inherit a requirement it does not have would have meant the
     * page sending a placeholder name for the host and the DLL to carry and ignore. */
    if (verb == L2CHILL_PLEDGE_GRADES) {
        g_inject[2] = 0xD0;
        g_inject[3] = 0x1A;
        g_inject[4] = 0x00;
        return inject_done(5);
    }

    if (!name || !name[0])
        return 0;

    switch (verb) {
    case L2CHILL_PLEDGE_WAR_START:
    case L2CHILL_PLEDGE_WAR_STOP:
        g_inject[2] = (verb == L2CHILL_PLEDGE_WAR_START) ? 0x4D : 0x4F;
        at = inject_s(3, name);
        return at ? inject_done(at) : 0;

    case L2CHILL_PLEDGE_TITLE:
        /* RequestGiveNickName takes the target and the title. An EMPTY title is legal and is how
         * a title is cleared, so a missing `extra` is passed through as "" rather than refused. */
        g_inject[2] = 0x55;
        at = inject_s(3, name);
        if (!at)
            return 0;
        at = inject_s(at, extra ? extra : "");
        return at ? inject_done(at) : 0;

    /* The three that ASK. Two name a member and one takes nothing; all three are the 0xd0 family
     * with a two-byte sub-opcode, which is the same shape RequestChangePartyLeader uses. */
    case L2CHILL_PLEDGE_MEMBERINFO:
    case L2CHILL_PLEDGE_POWERINFO:
        g_inject[2] = 0xD0;
        g_inject[3] = (verb == L2CHILL_PLEDGE_MEMBERINFO) ? 0x1D : 0x1B;
        g_inject[4] = 0x00;
        inject_d(5, 0);                 /* the leading D both handlers read and ignore */
        at = inject_s(9, name);
        return at ? inject_done(at) : 0;

    case L2CHILL_PLEDGE_PRIVS: {
        /* "rank|privileges". Both are numbers, so both are parsed here rather than being carried
         * as text into the packet -- and the rank is bounded because the server indexes with it. */
        unsigned int rank = 0, privs = 0;
        int i;

        if (!extra)
            return 0;
        for (i = 0; name[i]; i++) {
            if (name[i] < '0' || name[i] > '9')
                return 0;
            rank = rank * 10 + (unsigned int)(name[i] - '0');
        }
        for (i = 0; extra[i]; i++) {
            if (extra[i] < '0' || extra[i] > '9')
                return 0;
            privs = privs * 10 + (unsigned int)(extra[i] - '0');
        }
        /* Grades run 1..9 and CP_ALL is 8388606; anything above it has bits the server does not
         * define, which is a page fault rather than a leader's intention. */
        if (rank < 1 || rank > 9 || privs > 8388606u)
            return 0;

        g_inject[2] = 0xC0;
        inject_d(3, rank);
        inject_d(7, 2);                 /* action 2 is "set"; 1 only asks */
        inject_d(11, privs);
        /* 15: two of length prefix, one opcode, three D. Which is also the next free offset --
         * the invariant inject_done documents, and the one the generic builders once got wrong. */
        return inject_done(15);
    }

    /* ASK WHAT A RANK MAY DO. The same packet with action 1 and no privileges word -- readImpl
     * reads the third D only when the action is 2, so sending one here would leave four bytes
     * the server does not consume.
     *
     * THE RANK IS REMEMBERED because the answer does not carry it: ManagePledgePower is an
     * opcode, two zeros and the mask. Stored before the packet goes out rather than after, so a
     * reply that arrives while this function is still running cannot be matched against the
     * previous question. */
    case L2CHILL_PLEDGE_RANKPRIVS: {
        unsigned int rank = 0;
        int i;

        for (i = 0; name[i]; i++) {
            if (name[i] < '0' || name[i] > '9')
                return 0;
            rank = rank * 10 + (unsigned int)(name[i] - '0');
        }
        if (rank < 1 || rank > 9)
            return 0;

        g_rank_asked = (int)rank;
        g_inject[2] = 0xC0;
        inject_d(3, rank);
        inject_d(7, 1);                 /* action 1 asks and changes nothing */
        return inject_done(11);
    }

    /* Dismiss BY NAME, which the clan window could not do before: the existing action reads the
     * current target, and a roster is a list of people who are mostly elsewhere. */
    case L2CHILL_PLEDGE_OUST:
        g_inject[2] = 0x27;
        at = inject_s(3, name);
        return at ? inject_done(at) : 0;

    case L2CHILL_PLEDGE_GRADE: {
        unsigned int grade = 0;
        int i;

        if (!extra)
            return 0;
        for (i = 0; extra[i]; i++) {
            if (extra[i] < '0' || extra[i] > '9')
                return 0;
            grade = grade * 10 + (unsigned int)(extra[i] - '0');
        }
        /* Grades run 1..9 in this chronicle, 1 being the leader's. Bounded here because the
         * value ends up in a D the server indexes with. */
        if (grade < 1 || grade > 9)
            return 0;
        g_inject[2] = 0xD0;
        g_inject[3] = 0x1C;
        g_inject[4] = 0x00;
        at = inject_s(5, name);
        if (!at)
            return 0;
        inject_d(at, grade);
        return inject_done(at + 4);
    }

    default:
        return 0;
    }
}

/* The name the SERVER gave somebody on our party roster, or NULL for an id that is not on it.
 *
 * Deliberately not party_slot_for: that one hands out a fresh slot for an unknown id, which is
 * right for a packet arriving about somebody and catastrophic here -- it would grow the roster
 * with an empty name every time the page named a stranger, and then send a packet naming "".
 */
static const char *party_member_name(unsigned int obj)
{
    unsigned int i;

    if (!obj)
        return 0;
    for (i = 0; i < g_party.count; i++)
        if (g_party.members[i].obj == obj && g_party.members[i].name[0])
            return g_party.members[i].name;
    return 0;
}

/* Remove somebody from the party, or hand them the party. Both name a player with a writeS and
 * differ by one opcode, which is why they share a builder -- the same grouping queue_pledge uses.
 *
 * THE ID IS RESOLVED HERE rather than being handed a name from the page. That is the whole reason
 * this exists next to name_packet instead of being a second caller of it: name_packet reads the
 * current TARGET, the page cannot be trusted with a name of its own choosing, and the roster the
 * server sent us is the one source that is both explicit and ours. An id nobody on the roster
 * owns is refused, which is the same refusal name_packet makes when nothing is targeted and for
 * the same reason -- the alternative is a packet the server answers about the wrong person.
 *
 * THE LEADER CHECK IS MADE HERE, and the first version of this function argued its way out of
 * making it. The argument was that a local copy of who leads is only as fresh as the last roster
 * packet and the server refuses these two anyway. Both halves were true and the conclusion was
 * still wrong, because the page's own test turned out to be the fragile one: it infers leadership
 * from the leader's id being absent from the roster, and a roster that was one member short --
 * which it was, on every join, until parse_party_all stopped trusting the header count -- makes
 * every member look like the leader. Two independent tests of the same fact is how that stayed
 * invisible for exactly as long as they agreed.
 *
 * This one is not an inference. g_vitals.obj_id is our own object id out of UserInfo and
 * leader_obj is the id the party header carries, so the test is an equality between two things
 * the server said, and a leader change always arrives as DeleteAll plus the whole list again --
 * never a silent delta -- so there is no window where this is stale and the roster is not.
 */
static int queue_party_name(unsigned int verb, unsigned int obj)
{
    const char *name = party_member_name(obj);
    int at;

    if (!name)
        return 0;
    if (!g_vitals.have || !g_party.leader_obj || g_vitals.obj_id != g_party.leader_obj)
        return 0;

    switch (verb) {
    case L2CHILL_PARTY_OUST_V:
        g_inject[2] = 0x2C;
        at = inject_s(3, name);
        return at ? inject_done(at) : 0;

    case L2CHILL_PARTY_LEADER_V:
        g_inject[2] = 0xD0;
        g_inject[3] = 0x04;
        g_inject[4] = 0x00;
        at = inject_s(5, name);
        return at ? inject_done(at) : 0;

    default:
        return 0;
    }
}

/* ASSIST: take the target of a party member, which is what the client's own party window does on
 * a right-click -- PartyWnd.uc calls a native RequestAssist with that row's object id.
 *
 * Two lookups and no new packet. The member must be on the roster, and we must have SEEN them
 * pick something: TargetSelected is broadcast to players in range, so a member fighting on the
 * far side of the map is somebody whose target we do not know. That is a refusal rather than a
 * guess, and it is the same blind spot the client's own button has, since this is the packet it
 * reads too.
 *
 * Then it is an ordinary Action on that object id -- the identical packet targeting a member
 * sends, pointed one hop further along.
 */
static int queue_assist(unsigned int member_obj)
{
    unsigned int i;

    for (i = 0; i < g_party.count; i++) {
        if (g_party.members[i].obj == member_obj)
            return g_party.members[i].target_obj ?
                   queue_action(g_party.members[i].target_obj) : 0;
    }
    return 0;
}

/* Say2 (0x38): S text, D type, and S target when the type is a whisper.
 *
 * THE CHANNEL IS CHECKED AGAINST A LIST, which is the one thing here that can be. A player can
 * type into any channel they are entitled to and the server decides entitlement -- but the set of
 * channels that EXIST is fixed, and a number outside it is a page fault rather than a player's
 * intention. Announcements and the GM channels are deliberately not in the list: the server
 * refuses them for anybody who has not earned them, and offering a button that can only produce a
 * refusal is worse than not offering it.
 *
 * 100 characters is the client's own limit on a line, so this is the same sentence the player
 * could have typed. The buffer is 256 bytes and a 100-character line is 202 of them plus eleven
 * of frame and type, which is why the whisper's recipient is bounded far below what its field
 * allows -- a long name after a long sentence is the one combination that would not fit.
 */
static int queue_say(int type, const char *text, const char *to)
{
    int at;

    if (!text || !text[0])
        return 0;
    switch (type) {
    case L2CHILL_CHAT_ALL:
    case L2CHILL_CHAT_SHOUT:
    case L2CHILL_CHAT_TELL:
    case L2CHILL_CHAT_PARTY:
    case L2CHILL_CHAT_CLAN:
    case L2CHILL_CHAT_TRADE:
    case L2CHILL_CHAT_ALLIANCE:
    case L2CHILL_CHAT_HERO:
        break;
    default:
        return 0;
    }
    if (type == L2CHILL_CHAT_TELL && (!to || !to[0]))
        return 0;                               /* a whisper to nobody is not a whisper */

    g_inject[2] = 0x38;
    at = inject_s_u8(3, text, 100);
    if (!at)
        return 0;
    inject_d(at, (unsigned int)type);
    at += 4;
    if (type == L2CHILL_CHAT_TELL) {
        at = inject_s_u8(at, to, 16);
        if (!at)
            return 0;
    }
    return inject_done(at);
}

/* RequestSetPledgeCrest (0x53): D length, then that many raw bytes.
 *
 * THE FIRST PACKET HERE THAT CARRIES BINARY, and the inject buffer is 256 bytes -- which is
 * exactly the largest crest the game accepts, and therefore not enough room for one plus the
 * seven bytes of frame, opcode and length around it. So this writes into g_inject directly with
 * the size checked against the buffer rather than against the crest limit: the two happen to be
 * the same number today and the buffer is the one that must hold.
 */
static int queue_set_crest(const unsigned char *img, unsigned int n)
{
    const int framed = 2 + 1 + 4 + (int)n;

    if (n > L2CHILL_CREST_BYTES || framed > (int)sizeof(g_inject) || g_inject_len)
        return 0;

    g_inject[2] = 0x53;
    inject_d(3, n);
    if (n)
        memcpy(g_inject + 7, img, n);
    return inject_done(framed);
}

/* An object id and a count, which is the shape of destroying and crystallizing alike. Separate
 * from queue_drop_item because that one also carries the character's POSITION -- the ground needs
 * somewhere to put the item and these two do not. */
/* BUY FROM AN NPC: RequestBuyItem (0x1f) -- D listId, D how many LINES, then the item id and the
 * quantity for each. One line, always, so the second D is 1.
 *
 * THE LIST ID IS QUOTED BACK and the server checks it against the shop it opened, which is what
 * makes this safe to drive from a page: an id from a shop the player has walked away from is
 * refused there rather than trusted here. */
static int queue_shop_buy(unsigned int list_id, unsigned int item_id, unsigned int count)
{
    if (!item_id || !count || g_inject_len)
        return 0;
    g_inject[2] = 0x1F;
    inject_d(3, list_id);
    inject_d(7, 1);
    inject_d(11, item_id);
    inject_d(15, count);
    return inject_done(19);
}

/* TAKE A LINE OF AN EXCHANGE: MultiSellChoose (0xa7) -- D listId, D entryId, D amount.
 *
 * THE ENTRY ID IS PASSED THROUGH UNTOUCHED. The server recovers the entry with entryId / 100000
 * and the enchant level with entryId % 100000, so it is a compound number and not an index --
 * renumbering it, or "fixing" it to be zero-based, asks for a different trade than the one the
 * player pressed. */
static int queue_msell_pick(unsigned int list_id, unsigned int entry_id, unsigned int amount)
{
    if (!entry_id || !amount || g_inject_len)
        return 0;
    g_inject[2] = 0xA7;
    inject_d(3, list_id);
    inject_d(7, entry_id);
    inject_d(11, amount);
    return inject_done(15);
}

/* SELL TO ONE: RequestSellItem (0x1e) -- D listId, D lines, then the object id, the item id and
 * the quantity.
 *
 * THE ITEM ID IS LOOKED UP HERE rather than carried from the page. The packet wants both ids and
 * a page that sent them could send a pair that do not belong together; the bag we already track
 * knows which item a given object is, so there is one thing to be wrong about instead of two --
 * and being wrong about it means the object is not ours, which this refuses. */
static int queue_shop_sell(unsigned int list_id, unsigned int obj, unsigned int count)
{
    unsigned int i, item_id = 0;

    if (!obj || !count || g_inject_len)
        return 0;
    for (i = 0; i < g_item_count; i++)
        if (g_items[i].obj_id == obj) { item_id = g_items[i].item_id; break; }
    if (!item_id)
        return 0;

    g_inject[2] = 0x1E;
    inject_d(3, list_id);
    inject_d(7, 1);
    inject_d(11, obj);
    inject_d(15, item_id);
    inject_d(19, count);
    return inject_done(23);
}

static int queue_item_count(unsigned int opcode, unsigned int obj, unsigned int count)
{
    if (!obj || !count || g_inject_len)
        return 0;
    g_inject[2] = (unsigned char)opcode;
    inject_d(3, obj);
    inject_d(7, count);
    return inject_done(11);       /* 2 prefix + 1 opcode + two D */
}

/* DlgAnswer (0xc5): D messageId, D answer, D requestId -- the reply to ConfirmDlg.
 *
 * The message id is echoed back rather than being anything we choose, which is how the server
 * tells one outstanding question from another. */
static int queue_dlg_answer(unsigned int msg_id, int yes, unsigned int request_id)
{
    if (g_inject_len)
        return 0;
    g_inject[2] = 0xC5;
    inject_d(3, msg_id);
    inject_d(7, yes ? 1u : 0u);
    inject_d(11, request_id);
    return inject_done(15);
}

/* RequestBypassToServer (0x21): one writeS, the token the page carried.
 *
 * inject_s caps at 32 characters, which is a NAME's bound and far too short for a bypass -- an
 * encoded one carries the original command plus the server's token. inject_s_u8 takes the limit
 * as an argument and handles the UTF-8 the page hands back, so it serves here with the bypass
 * block's own size as the bound. */
static int queue_bypass(const char *text)
{
    int at;

    if (!text || !text[0])
        return 0;
    g_inject[2] = 0x21;
    at = inject_s_u8(3, text, 200);
    return at ? inject_done(at) : 0;
}

static int queue_bar_action(unsigned int code)
{
    int framed = 0;

    /* Socials first: a contiguous block, and the server PUNISHES an id outside 2..13 as an
     * "internal Social Action" rather than ignoring it, so the range is checked here and not
     * only in the page. */
    if (code >= L2CHILL_DO_SOCIAL + L2CHILL_DO_SOCIAL_MIN &&
        code <= L2CHILL_DO_SOCIAL + L2CHILL_DO_SOCIAL_MAX) {
        framed = 5 + 2;                         /* C opcode, D actionId */
        g_inject[2] = 0x1B;
        inject_d(3, code - L2CHILL_DO_SOCIAL);
    } else {
        unsigned int use = 0;                   /* a RequestActionUse id, when it is one */

        switch (code) {
        case L2CHILL_DO_ATTACK:
            if (!g_target.obj)
                return 0;
            framed = 18 + 2;                    /* C opcode, D obj, D x, D y, D z, C attackId */
            g_inject[2] = 0x0A;
            inject_d(3, g_target.obj);
            inject_d(7, 0); inject_d(11, 0); inject_d(15, 0);   /* origin: we did not click */
            g_inject[19] = 0;
            break;

        case L2CHILL_DO_UNTARGET:
            framed = 3 + 2;                     /* C opcode, H unused */
            g_inject[2] = 0x37;
            g_inject[3] = 0;
            g_inject[4] = 0;
            break;

        case L2CHILL_DO_SELF:
            /* Clicking on yourself, which already has a builder. */
            return g_vitals.have && queue_action(g_vitals.obj_id);

        case L2CHILL_DO_NEXT_TARGET: {
            /* The same packet a mouse click on the monster sends, on an object id we picked
             * instead of the player. Nothing here is a workaround: the client chooses locally
             * too, and then sends exactly this. */
            const unsigned int obj = nearest_hostile();
            return obj && queue_action(obj);
        }

        case L2CHILL_DO_PICKUP: {
            const unsigned int obj = nearest_ground_item();
            return obj && queue_action(obj);
        }

        /* NOTHING BUT CONSTANTS. One opcode, and at most one D the server reads as a yes/no or
         * a command number. Table-shaped on purpose: every one of these is the same packet with
         * a different byte, and writing them out individually is how the list stops being
         * checkable against the handler table it came from. */
        case L2CHILL_DO_PARTY_LEAVE:    return simple_packet(0x2B, -1, 0);
        case L2CHILL_DO_PARTY_DISBAND:  return simple_packet(0x2D, -1, 0);
        case L2CHILL_DO_CLAN_DISSOLVE:  return simple_packet(0x28, -1, 0);
        case L2CHILL_DO_PARTY_ACCEPT:   return simple_packet(0x2A, 1, 0);
        case L2CHILL_DO_PARTY_DECLINE:  return simple_packet(0x2A, 0, 0);
        case L2CHILL_DO_CLAN_LEAVE:     return simple_packet(0x26, -1, 0);
        case L2CHILL_DO_CLAN_ACCEPT:    return simple_packet(0x25, 1, 0);
        case L2CHILL_DO_CLAN_DECLINE:   return simple_packet(0x25, 0, 0);
        case L2CHILL_DO_ALLY_LEAVE:     return simple_packet(0x84, -1, 0);
        case L2CHILL_DO_ALLY_DISSOLVE:  return simple_packet(0x86, -1, 0);
        case L2CHILL_DO_STORE_SELL:     return simple_packet(0x73, -1, 0);
        case L2CHILL_DO_STORE_BUY:      return simple_packet(0x90, -1, 0);
        case L2CHILL_DO_TRADE_ACCEPT:   return simple_packet(0x44, 1, 0);
        case L2CHILL_DO_TRADE_CONFIRM:  return simple_packet(0x17, 1, 0);
        case L2CHILL_DO_TRADE_CANCEL:   return simple_packet(0x17, 0, 0);
        case L2CHILL_DO_FRIEND_ACCEPT:  return simple_packet(0x5F, 1, 0);
        /* The declines, which only became necessary when the panel took over the dialog: while
         * the client's own was still on screen there was always something else to press no with. */
        case L2CHILL_DO_TRADE_DECLINE:  return simple_packet(0x44, 0, 0);
        case L2CHILL_DO_FRIEND_DECLINE: return simple_packet(0x5F, 0, 0);
        case L2CHILL_DO_ALLY_ACCEPT:    return simple_packet(0x83, 1, 0);
        case L2CHILL_DO_ALLY_DECLINE:   return simple_packet(0x83, 0, 0);
        case L2CHILL_DO_TO_VILLAGE:     return simple_packet_d(0x6D, 0);   /* the "To Village" button */
        case L2CHILL_DO_ITEM_LIST:      return simple_packet(0x0F, -1, 0);  /* refresh the bag (ItemList) */
        case L2CHILL_DO_RESTART:        return simple_packet(0x46, -1, 0);
        case L2CHILL_DO_LOGOUT:         return simple_packet(0x09, -1, 0);
        case L2CHILL_DO_MINIMAP:        return simple_packet(0xCD, -1, 0);
        case L2CHILL_DO_QUESTS:         return simple_packet(0x63, -1, 0);
        /* RequestUserCommand: one D naming the command. 52 is /unstuck, which is the Escape
         * button every player looks for when the geometry has eaten them. */
        case L2CHILL_DO_UNSTUCK:        return simple_packet(0xAA, 52, 0);
        case L2CHILL_DO_MOUNT_CMD:      return simple_packet(0xAA, 61, 0);
        case L2CHILL_DO_DISMOUNT_CMD:   return simple_packet(0xAA, 62, 0);
        /* The 0xd0 family: the opcode is followed by a two-byte sub-opcode. */
        case L2CHILL_DO_DUEL_SURRENDER: return simple_packet(0xD0, -1, 0x30);
        case L2CHILL_DO_DUEL_ACCEPT:    return duel_answer();

        /* THE CURRENT TARGET'S OBJECT ID. Clan and ally invites take one directly, which makes
         * them easier than the party invite below rather than harder. */
        case L2CHILL_DO_TRADE_ASK:
            return g_target.obj && simple_packet_d(0x15, g_target.obj);
        case L2CHILL_DO_ALLY_INVITE:
            return g_target.obj && simple_packet_d(0x82, g_target.obj);
        case L2CHILL_DO_CLAN_INVITE:
            if (!g_target.obj)
                return 0;
            framed = 9 + 2;                     /* C opcode, D target, D pledgeType */
            g_inject[2] = 0x24;
            inject_d(3, g_target.obj);
            inject_d(7, 0);                     /* 0 = the main clan, -1 = academy */
            break;

        /* THE CURRENT TARGET'S NAME. Refused rather than sent empty when the target is not a
         * player we have a CharInfo for -- see target_player_name. */
        case L2CHILL_DO_PARTY_INVITE:   return name_packet(0x29, 0, 1);
        case L2CHILL_DO_PARTY_OUST:     return name_packet(0x2C, 0, 0);
        case L2CHILL_DO_CLAN_OUST:      return name_packet(0x27, 0, 0);
        case L2CHILL_DO_FRIEND_ADD:     return name_packet(0x5E, 0, 0);
        case L2CHILL_DO_FRIEND_DEL:     return name_packet(0x61, 0, 0);
        case L2CHILL_DO_PARTY_LEADER:   return name_packet(0xD0, 0x0004, 0);
        case L2CHILL_DO_DUEL_ASK:       return name_packet(0xD0, 0x0027, 1);

        case L2CHILL_DO_CRAFT_DWARF:  use = 37; break;
        case L2CHILL_DO_CRAFT_COMMON: use = 51; break;
        case L2CHILL_DO_SIT:          use = 0;  break;
        case L2CHILL_DO_RUN:          use = 1;  break;
        case L2CHILL_DO_MOUNT:        use = 38; break;
        case L2CHILL_DO_PET_FOLLOW:   use = 15; break;
        case L2CHILL_DO_PET_ATTACK:   use = 16; break;
        case L2CHILL_DO_PET_STOP:     use = 17; break;
        /* 19 FOR A PET, 52 FOR A SERVITOR. The server guards each with an instanceof against the
         * other's class and answers a failed guard with silence, so the wrong one of these is
         * indistinguishable from a packet that never arrived. See the note in shareframe.h. */
        case L2CHILL_DO_PET_UNSUMMON: use = g_pet.summon ? 52 : 19; break;
        /* Both need something targeted, and the server checks `target != null` before doing
         * anything. Refused here as well, so the log says which of the two happened rather than
         * leaving a button that silently does nothing when nothing is selected. */
        case L2CHILL_DO_PET_GOTO:
            if (!g_target.obj)
                return 0;
            use = 53;
            break;

        /* The pet's pickup is not a RequestActionUse at all -- the server has no action id for
         * it -- so it is built here rather than falling through to the `use` path below. */
        case L2CHILL_DO_PET_PICKUP: {
            const unsigned int obj = nearest_ground_item();
            return obj && g_pet.obj && simple_packet_d(0x8F, obj);
        }
        default:
            return 0;
        }

        if (framed == 0) {
            /* RequestActionUse (0x45): D actionId, D ctrlPressed, C shiftPressed. The middle
             * field is a D and not a C -- the server reads readD() there -- and getting that
             * wrong shifts the shift byte and desynchronises everything after this packet. */
            framed = 10 + 2;
            g_inject[2] = 0x45;
            inject_d(3, use);
            inject_d(7, 0);                     /* ctrl */
            g_inject[11] = 0;                   /* shift */
        }
    }

    g_inject[0] = (unsigned char)(framed & 0xFF);
    g_inject[1] = (unsigned char)((framed >> 8) & 0xFF);
    g_inject_len = framed;
    return 1;
}

/* ----------------------------------------------------------------- the bridge
 *
 * Everything the client sends is decrypted with its key and re-encrypted with ours before it
 * leaves. That sounds like a lot of machinery to add to a working connection, and it buys the
 * one thing nothing else could: a packet of ours can be slipped into the stream without the
 * client ever knowing, because from the client's point of view nothing changed at all.
 *
 * Until the first injection the two keys are identical and the output is byte-for-byte the
 * input -- proven on live traffic before any of this was written: a hundred packets out of a
 * hundred re-encrypted to exactly what the client produced. That is also what makes the
 * fallback below honest.
 *
 * WHAT CAN GO WRONG HERE IS BUFFERING, NOT CRYPTO. A short send leaves bytes we have already
 * told the client we accepted, so they have to be held and flushed later; losing or reordering
 * them corrupts the stream just as thoroughly as a wrong key would. So:
 *
 *   - we return `len` to the client only once its bytes are safely in our own buffer
 *   - the queue is drained on every send AND every recv, because a quiet client would
 *     otherwise leave our tail sitting there
 *   - anything unexpected falls back to passing bytes straight through, which is safe
 *     precisely because nothing has been injected yet. After an injection it is not, and the
 *     code says so rather than pretending
 */
/* ON, at the owner's word. The crypto underneath is proven -- a hundred packets out of a hundred
 * re-encrypted to exactly what the client produced, on live traffic -- but what is unproven is
 * the BUFFERING, and that is the half that can corrupt a stream a correct cipher cannot save.
 *
 * It is a switch rather than a default because turning it on is the step that can cost a live
 * session, and this client has already paid twice for changes it did not ask for. Flip it,
 * rebuild, and the first launch either works exactly as before -- the output is byte-identical
 * until something is injected -- or fails immediately and visibly at login, which is the good
 * kind of failure. */
static void bridge_lock(void)
{
    if (g_bridge_cs_ready)
        EnterCriticalSection(&g_bridge_cs);
}

static void bridge_unlock(void)
{
    if (g_bridge_cs_ready)
        LeaveCriticalSection(&g_bridge_cs);
}

static void bridge_fallback(struct sock_watch *w, const char *why)
{
    if (w->tx_dead)
        return;
    w->tx_dead = 1;
    g_bridge_live = 0;
    if (w->tx_committed)
        log_line("bridge failed AFTER injecting (%s); this connection cannot recover", why);
    else
        log_line("bridge off (%s); bytes pass through untouched from here", why);
}

/* Push whatever is queued. Returns 0 if the socket refused everything, which is not an error --
 * it is back pressure, and the remainder waits for the next opportunity. */
static void bridge_flush(struct sock_watch *w, SOCKET s)
{
    while (w->tx_out_len > 0) {
        const int sent = real_send(s, (const char *)w->tx_out, w->tx_out_len, 0);
        if (sent <= 0)
            return;                     /* would block, or the socket is going away */
        if (sent < w->tx_out_len)
            memmove(w->tx_out, w->tx_out + sent, (size_t)(w->tx_out_len - sent));
        w->tx_out_len -= sent;
    }
}

/* Encrypt a packet of ours with the SERVER-facing key and queue it. The client's key is not
 * touched and never will be -- that is the whole difference from the route that broke a
 * client. */
static int bridge_inject(struct sock_watch *w, const unsigned char *framed, int framed_len)
{
    const int body_len = framed_len - 2;

    if (!w->tx_live || w->tx_dead)
        return 0;
    if (w->tx_out_len + framed_len > (int)sizeof(w->tx_out))
        return 0;

    memcpy(w->tx_out + w->tx_out_len, framed, (size_t)framed_len);
#ifdef MYTHIC_NO_CRYPT
    /* MythicLand's stream is plaintext both ways, so the client sends unencrypted and the server
     * expects unencrypted. Encrypting our injected packet would be the one garbled packet in a
     * plaintext stream -- send it exactly as built. */
    (void)body_len;
#else
    l2_game_encrypt(w->tx_out + w->tx_out_len + 2, body_len, w->srv_key);
    l2_game_advance(w->srv_key, body_len);
#endif
    w->tx_out_len += framed_len;
    w->tx_committed = 1;
    return 1;
}

/* Send anything of ours that is waiting, then drain the queue.
 *
 * Called from BOTH hooks, and that is the point. It first lived only in the send path, so a
 * queued packet waited for the client to say something -- and a player standing still says
 * nothing. Casts sat queued for seconds, and the click that arrived meanwhile found the queue
 * busy and fell back to typing, which is how a half-typed message ended up going out with
 * "/useskill" appended to it.
 *
 * recv is the call that always happens: the server talks constantly even when the player does
 * not. Between the two, a queued packet leaves within milliseconds. */
static void bridge_pump_locked(struct sock_watch *w, SOCKET s)
{
    if (!w->tx_live || w->tx_dead)
        return;

    if (g_inject_len) {
        if (bridge_inject(w, g_inject, g_inject_len))
            log_line("injected 0x%02X, %d bytes, through the bridge",
                     g_inject[2], g_inject_len - 2);
        else
            log_line("injection dropped: the bridge could not take it");
        g_inject_len = 0;
    }
    bridge_flush(w, s);
}

static void bridge_pump(struct sock_watch *w, SOCKET s)
{
    bridge_lock();
#ifdef MYTHIC_NO_CRYPT
    /* MythicLand: no tx_out machinery. Our queued packet is already correct plaintext, so send
     * it straight out on the game socket. The client's own bytes are NOT routed through here
     * (see my_send) -- they go out untouched -- so there is nothing to reframe or re-encrypt. */
    (void)w;
    /* Never between the halves of a client packet: after a SHORT client send the next bytes on the
     * wire must be the rest of that packet, or the server reads our packet as its tail. */
    if (g_inject_len > 0 && s != INVALID_SOCKET && !g_client_partial) {
        const int err0 = WSAGetLastError();
        const int n = real_send(s, (const char *)g_inject, g_inject_len, 0);
        if (n == g_inject_len) {
            if (g_inject_sent == 0)
                log_line("injected 0x%02X, %d bytes (direct)", g_inject[2], g_inject_len - 2);
            g_inject_len = 0;
            g_inject_sent = 0;
        } else if (n > 0) {
            /* a short write: keep the unsent TAIL queued; the client's next send is held back
             * (my_send) until it is out, so the stream stays framed */
            memmove(g_inject, g_inject + n, (size_t)(g_inject_len - n));
            g_inject_len -= n;
            g_inject_sent += n;
            log_line("injection: short write (%d sent, %d left) -- the rest goes first next time", n, g_inject_len);
        }
        /* n <= 0 (WSAEWOULDBLOCK): the packet stays queued for the next pump */
        WSASetLastError(err0);
    }
#else
    bridge_pump_locked(w, s);
#endif
    bridge_unlock();
}

/* Anything queued, sent immediately, from any thread. This is what removes the wait for the
 * client to speak. */
static void bridge_kick(void)
{
    struct sock_watch *w;

    if (!g_bridge_live || g_bridge_sock == INVALID_SOCKET)
        return;
    w = find_watch(g_bridge_sock);
    if (!w)
        return;
    bridge_pump(w, g_bridge_sock);
}

/* The client's bytes, on their way out. */
static void bridge_send(struct sock_watch *w, SOCKET s, const unsigned char *data, int len)
{
    bridge_lock();
    if (len > (int)sizeof(w->tx_in) - w->tx_in_len) {
        bridge_unlock();
        bridge_fallback(w, "more at once than the frame buffer holds");
        return;
    }
    memcpy(w->tx_in + w->tx_in_len, data, (size_t)len);
    w->tx_in_len += len;

    for (;;) {
        int plen, body_len;

        if (w->tx_in_len < 2)
            break;
        plen = (int)w->tx_in[0] | ((int)w->tx_in[1] << 8);
        if (plen < 3 || plen > (int)sizeof(w->tx_in)) {
            bridge_fallback(w, "outbound framing lost");
            bridge_unlock();
            return;
        }
        if (w->tx_in_len < plen)
            break;                      /* a partial packet; wait for the rest */

        body_len = plen - 2;
        if (w->tx_out_len + plen > (int)sizeof(w->tx_out)) {
            bridge_fallback(w, "the send queue backed up");
            bridge_unlock();
            return;
        }

        /* Read it with the client's key, write it with the server's. Before any injection
         * these are the same key and the bytes come out unchanged. */
#ifndef MYTHIC_NO_CRYPT
        l2_game_decrypt(w->tx_in + 2, body_len, w->ob_key);
#endif
        /* On MythicLand the client sends PLAINTEXT, so tx_in is already readable and there is
         * nothing to decrypt. Crucially, we also do NOT re-encrypt below: once we inject a
         * packet srv_key would advance past ob_key, and a decrypt/re-encrypt with mismatched
         * keys would turn the client's own plaintext packets into garbage. Pass them verbatim. */

        /* DIAGNOSTIC: log the client's OWN RequestUseItem so a hand double-click can be compared
         * against what queue_use_item injects. Reveals (a) the true object id for a given item and
         * (b) whether MythicLand's UseItem carries more than the standard {opcode, D objectId}. */
        if (w->tx_in[2] == 0x14) {
            unsigned int cobj = (body_len >= 5) ? rd32(w->tx_in + 3) : 0;
            unsigned int tail = (body_len >= 9) ? rd32(w->tx_in + 7) : 0;
            log_line("CLIENT UseItem: body_len=%d obj=%u tail=%u", body_len, cobj, tail);
        }

        /* THE SESSION KEYS STILL HAVE TO BE READ. Taking over my_send skips the handshake
         * reader that used to do it, and auto-pairing would simply stop -- silently, since
         * nothing about pairing reports a packet it never saw. The first encrypted packet the
         * client sends is AuthLogin, and it is decrypted right here, so this is now where that
         * happens. */
        if (!w->done) {
            if (!capture_session(w->tx_in + 2, body_len))
                log_line("first encrypted packet was not AuthLogin (id %02X, %d bytes)",
                         w->tx_in[2], body_len);
            w->done = 1;
        }

        /* And the opcode histogram, for the same reason: it is the only cheap proof that the
         * cipher state is still right, and it lived in the reader we are bypassing. */
        w->ob_packets++;
        w->ob_seen[w->tx_in[2]]++;

        /* Acting in the WORLD means any shop or dialog window is behind the player now. None of
         * these can be sent while a quantity field has the keyboard, so seeing one is proof the
         * moment has passed -- and without it the flag would stick exactly the way the chat
         * state did. Moving, clicking something, and casting.  */
        if (w->tx_in[2] == 0x01 || w->tx_in[2] == 0x04 || w->tx_in[2] == 0x2F)
            g_modal_at = 0;

        /* Say2 (0x38) means a message was just SENT, so the chat line is closed now whatever we
         * believed. Free, exact, and it repairs the one thing the keyboard tracking cannot see:
         * a line opened with the mouse ends the same way as one opened with Enter, and this
         * catches the end even when the beginning was missed. */
        if (w->tx_in[2] == 0x38)
            g_chat_open = 0;
        if (w->ob_packets == 100u || (w->ob_packets % 500u) == 0u) {
            int k, distinct = 0;
            for (k = 0; k < 256; k++)
                if (w->ob_seen[k])
                    distinct++;
            log_line("bridge: %u packets carried, %d distinct opcodes, %d bytes queued",
                     w->ob_packets, distinct, w->tx_out_len);
        }

#ifndef MYTHIC_NO_CRYPT
        l2_game_advance(w->ob_key, body_len);
#endif

        memcpy(w->tx_out + w->tx_out_len, w->tx_in, (size_t)plen);
#ifndef MYTHIC_NO_CRYPT
        l2_game_encrypt(w->tx_out + w->tx_out_len + 2, body_len, w->srv_key);
        l2_game_advance(w->srv_key, body_len);
#endif
        w->tx_out_len += plen;

        memmove(w->tx_in, w->tx_in + plen, (size_t)(w->tx_in_len - plen));
        w->tx_in_len -= plen;
    }

    bridge_pump(w, s);
}

#ifdef MYTHIC_NO_CRYPT
/* DIAGNOSTIC: dump the client's OWN outbound packets on MythicLand. They pass straight through the
 * bridge (my_send below) and are plaintext there, but nothing parses them -- so this is the only
 * place to see what the client sends. Casting a summon skill by hand then reveals the EXACT packet
 * (opcode + the id it carries), which is how we learn how MythicLand triggers servitor skills:
 * RequestActionUse (0x45) with an ACTION id, RequestMagicSkillUse (0x2F) with a SKILL id, or other.
 * The two high-frequency framing packets are skipped so the log stays readable. */
static int g_outpkt_logged;               /* OUTPKT lines this session (capped) */

static void mythic_capture_outbound(const unsigned char *buf, int len)
{
    int o = 0;
    while (o + 3 <= len) {
        int plen = (int)buf[o] | ((int)buf[o + 1] << 8);
        unsigned char op;
        if (plen < 3 || o + plen > len)
            break;                          /* partial/unframed -> the rest rides the next send */
        op = buf[o + 2];
        /* the player's own hand: a click on something (Action), an attack, a skill, a walk, an
         * item, a pet command -- the assist mode waits for a pause in these before it acts */
        if (g_frame && (op == 0x04 || op == 0x0A || op == 0x2F || op == 0x01 || op == 0x14 || op == 0x45))
            g_frame->player_act_ms = GetTickCount();
        if (op == 0x45 && plen >= 7) {
            /* RequestActionUse: D actionId. THIS is how a summon skill is triggered -- decode the
             * action id in decimal so it can be typed straight into the "Servitor casts" field. */
            unsigned int act = (unsigned int)buf[o + 3] | ((unsigned int)buf[o + 4] << 8) |
                               ((unsigned int)buf[o + 5] << 16) | ((unsigned int)buf[o + 6] << 24);
            log_line("SUMMON/ACTION: RequestActionUse action id = %u  (put this number in 'Servitor casts')", act);
        } else if (op != 0x48 && op != 0x01 && g_outpkt_logged < 400) {   /* skip ValidatePosition /
                                         * MoveBackwardToLocation (0x01, was 0x0F = RequestItemList) spam;
                                         * capped: each line is a file write inside the send hook */
            g_outpkt_logged++;
            int body = plen - 2, n = (body < 40) ? body : 40, j;
            char h[128];
            for (j = 0; j < n; j++) wsprintfA(h + j * 3, "%02X ", buf[o + 2 + j]);
            h[n * 3] = 0;
            log_line("OUTPKT op=0x%02X len=%d : %s", op, body, h);
        }
        o += plen;
    }
}
#endif

static int WSAAPI my_send(SOCKET s, const char *buf, int len, int flags)
{
    struct sock_watch *w;
    int rc, saved_error;

    /* Decided BEFORE anything is sent. Once the bridge owns a socket the client's bytes must
     * not also go out raw -- that would put every packet on the wire twice. */
    if (g_bridge_enabled && (w = find_watch(s)) != NULL && w->have_key && !w->tx_dead) {
        saved_error = WSAGetLastError();
#ifdef MYTHIC_NO_CRYPT
        /* MythicLand: send the client's OWN bytes straight to the server, untouched -- no
         * buffering, no reframing, no re-encryption. Then flush any packet we queued. This keeps
         * the proxy off the client's own send path entirely (the source of the manual-play
         * crashes) while still letting the bot inject its actions. */
        if (!w->tx_live) {
            w->tx_live = 1;
            g_bridge_live = 1;
            g_bridge_sock = s;
            log_line("bridge carrying this connection (direct passthrough)");
        }
        bridge_lock();
        /* the tail of a SHORT write of ours must go first -- the server is mid-packet */
        if (g_inject_sent > 0 && !g_client_partial) {
            bridge_pump(w, s);
            if (g_inject_sent > 0) {
                bridge_unlock();
                WSASetLastError(WSAEWOULDBLOCK);   /* the client retries; its framing is intact */
                return SOCKET_ERROR;
            }
        }
        mythic_capture_outbound((const unsigned char *)buf, len);   /* diagnostic: log client packets */
        rc = real_send(s, buf, len, flags);
        saved_error = WSAGetLastError();   /* THE CALL'S error, not the one from before it */
        if (rc > 0)
            g_client_partial = (rc < len); /* short: the client owes the rest; we wait for it */
        bridge_pump(w, s);                 /* flush our injection, if any (never mid-packet) */
        bridge_unlock();
        WSASetLastError(saved_error);
        return rc;                         /* the TRUE count: a short write must look short, or
                                            * the client never sends the rest */
#else
        if (!w->tx_live) {
            memcpy(w->ob_key, w->key, sizeof(w->ob_key));
            memcpy(w->srv_key, w->key, sizeof(w->srv_key));
            w->tx_live = 1;
            w->ob_live = 1;
            g_bridge_live = 1;
            g_bridge_sock = s;
            log_line("bridge carrying this connection");
        }
        bridge_send(w, s, (const unsigned char *)buf, len);
        WSASetLastError(saved_error);
        return len;                 /* accepted into our buffer, which is what matters */
#endif
    }

    rc = real_send(s, buf, len, flags);
    saved_error = WSAGetLastError();

    /* Feed what was actually SENT, not what was offered. A short send leaves the rest for a
     * later call, and counting the whole buffer here would frame the remainder twice. */
    if (rc > 0 && (w = find_watch(s)) != NULL) {
        if (!w->done && w->have_key)
            feed_stream(w, (const unsigned char *)buf, rc, 1);
        /* Runs for the whole session, unlike the handshake reader above. Watching only; see the
         * note on feed_outbound for what it is proving and why it has to be proven first. */
        feed_outbound(w, (const unsigned char *)buf, rc);

    }

    WSASetLastError(saved_error);
    return rc;
}

/* ----------------------------------------------------------------- input */

/* cef_event_flags_t, mirrored so this file need not include CEF headers. */
#define CEFMOD_SHIFT     (1u << 1)
#define CEFMOD_CONTROL   (1u << 2)
#define CEFMOD_ALT       (1u << 3)
#define CEFMOD_LBUTTON   (1u << 4)
#define CEFMOD_MBUTTON   (1u << 5)
#define CEFMOD_RBUTTON   (1u << 6)

/* The browser surface now covers the whole viewport at (0,0) and its background is
 * transparent, so the page draws its own small, movable window wherever it likes. Nothing
 * here needs to know where that window is -- see panel_hit(), which asks the pixels. */
#define PANEL_X 0
#define PANEL_Y 0

/* Alpha at or above this counts as "the panel is here". Anti-aliased window edges fade out,
 * so a low-but-not-zero threshold keeps a 1px halo from stealing clicks from the game. */
#define PANEL_ALPHA_MIN 24

static unsigned int cef_modifiers(void)
{
    unsigned int m = 0;
    if (GetKeyState(VK_SHIFT) & 0x8000)   m |= CEFMOD_SHIFT;
    if (GetKeyState(VK_CONTROL) & 0x8000) m |= CEFMOD_CONTROL;
    if (GetKeyState(VK_MENU) & 0x8000)    m |= CEFMOD_ALT;
    if (GetKeyState(VK_LBUTTON) & 0x8000) m |= CEFMOD_LBUTTON;
    if (GetKeyState(VK_MBUTTON) & 0x8000) m |= CEFMOD_MBUTTON;
    if (GetKeyState(VK_RBUTTON) & 0x8000) m |= CEFMOD_RBUTTON;
    return m;
}

/* Single producer (this thread), single consumer (the host), so no lock is needed -- each
 * side owns one index. A full ring drops the event rather than stalling the game's pump. */
static void push_input(unsigned int type, int x, int y, int button, int delta, unsigned int key)
{
    struct l2chill_input_event *e;
    unsigned int head, next;

    if (!g_frame)
        return;
    head = g_frame->in_head;
    next = (head + 1u) % L2CHILL_INPUT_CAP;
    if (next == g_frame->in_tail)
        return;
    e = &g_frame->in_ring[head];
    e->type = type;
    e->x = x;
    e->y = y;
    e->button = button;
    e->delta = delta;
    e->modifiers = cef_modifiers();
    e->key = key;
    MemoryBarrier();            /* publish the event before the index that exposes it */
    g_frame->in_head = next;
}

/* Does this screen point land on something the panel actually painted?
 *
 * The surface is viewport-sized and mostly transparent, so a rectangle test would swallow
 * every click on screen. Instead read the alpha of that pixel straight out of the shared
 * frame: opaque means the panel owns it, transparent means the game does. That is what lets
 * the page move, resize and close its own window without telling the client anything. */
/* The display-only rectangles, copied out of shared memory when the page changes them.
 *
 * A local copy rather than reading the shared fields directly, because panel_hit() runs on the
 * client's window thread for every mouse move and must not spin on a seqlock the host happens
 * to be inside. The copy is refreshed only when the counter moves, so the common case is one
 * comparison. */
static struct l2chill_rect g_passthru[L2CHILL_PASSTHRU_MAX];
static unsigned int g_passthru_count;
static unsigned int g_passthru_seen;

static void refresh_passthru(void)
{
    struct l2chill_rect staging[L2CHILL_PASSTHRU_MAX];
    unsigned int seq, count;

    if (!g_frame)
        return;
    seq = g_frame->passthru_seq;
    if (seq == g_passthru_seen || (seq & 1u))
        return;                          /* unchanged, or the host is mid-write */

    count = g_frame->passthru_count;
    if (count > L2CHILL_PASSTHRU_MAX)
        count = L2CHILL_PASSTHRU_MAX;

    /* Into a local first, and only into the live list once the counter has agreed.
     *
     * Copying straight into g_passthru would publish a TORN list on the one path that exists to
     * detect tearing: the seqlock check below would correctly say "try again", but the rects it
     * was checking would already be in use. A frame or two of nonsense rectangles is a click
     * that silently went to the wrong place, which is the exact failure this whole mechanism
     * exists to prevent. */
    memcpy(staging, (const void *)g_frame->passthru, count * sizeof(staging[0]));
    MemoryBarrier();
    if (g_frame->passthru_seq != seq)
        return;                          /* it moved under us; take the next one instead */

    memcpy(g_passthru, staging, count * sizeof(g_passthru[0]));
    g_passthru_count = count;
    g_passthru_seen = seq;
}

/* Does this screen point land on something the panel actually painted?
 *
 * The surface is viewport-sized and mostly transparent, so a rectangle test would swallow
 * every click on screen. Instead read the alpha of that pixel straight out of the shared
 * frame: opaque means the panel owns it, transparent means the game does. That is what lets
 * the page move, resize and close its own window without telling the client anything.
 *
 * Then one exception, and only one: a region the page has declared DISPLAY-ONLY. A target
 * frame, a buff bar and a radar are painted and opaque, so alpha alone would hand us every
 * click on them -- and none of those is a button. They are read while the player is clicking
 * past them at the game, so the pixels are ours and the click is not.
 *
 * THREE ANSWERS, not two:
 *
 *   0  not ours -- transparent, or off the surface entirely
 *   1  ours, and it takes input: swallow the message, mask the game's own reads
 *   2  painted but DISPLAY-ONLY: the game gets the message, and the page is told the cursor
 *      position anyway
 *
 * That third case exists because a boolean cost us hover. Tooltips on the buff row did nothing,
 * and the reason was structural rather than a bug in the page: a display-only region answered
 * "not ours", so the move was never forwarded, so the browser believed the cursor had never
 * arrived. Clicking through is about CLICKS. A mouse move changes nothing in the game on its
 * own, so both sides can have it, and that is the whole difference between a readout you can
 * click past and one you cannot read. */
static int panel_hit(int sx, int sy, int *px, int *py)
{
    const unsigned char *pixels;
    unsigned int i;
    int x, y;

    if (!g_texture || g_last_seq == 0 || !g_frame)
        return 0;
    x = sx - PANEL_X;
    y = sy - PANEL_Y;
    if (x < 0 || y < 0 || x >= g_frame->width || y >= g_frame->height)
        return 0;

    /* Rearranging the HUD: the page owns the whole surface until it says otherwise.
     *
     * This is what makes dragging possible at all. The alpha test reads the LAST PUBLISHED
     * frame, which is up to 100ms old, so a card chasing the cursor is always slightly behind
     * it -- the cursor sits over pixels the card has not reached, the test says "the game owns
     * this", the move is never forwarded and the drag dies two frames in. */
    if (g_frame->capture_all) {
        *px = x;
        *py = y;
        return 1;
    }

    /* BGRA: alpha is the 4th byte. Read from the shared buffer rather than the D3D texture
     * so this costs nothing and needs no lock -- a torn read here is one stale pixel. */
    pixels = L2CHILL_FRAME_PIXELS(g_frame);
    if (pixels[(size_t)y * g_frame->pitch + (size_t)x * 4 + 3] < PANEL_ALPHA_MIN)
        return 0;

    /* Alpha first and this second: transparent pixels are the overwhelming majority, and they
     * are already answered. This loop only runs where the page actually painted. */
    refresh_passthru();
    for (i = 0; i < g_passthru_count; i++) {
        const struct l2chill_rect *r = &g_passthru[i];
        if (x >= r->x && y >= r->y && x < r->x + r->w && y < r->y + r->h) {
            /* Painted, but for looking at. The coordinates are still filled in: the caller
             * forwards moves here so the page can hover, and sends the message on to the game
             * so the click still lands there. */
            *px = x;
            *py = y;
            return 2;
        }
    }

    *px = x;
    *py = y;
    return 1;
}

/* The client owns this window; we sit in front of its WndProc and take only what lands on
 * the panel. Anything we forward to CEF is SWALLOWED -- returning 0 rather than chaining --
 * because letting the game also see the click is what makes overlays feel broken: the camera
 * spins while you are trying to press a button. */
/* Swallowing the window message is NOT enough to keep a click out of the game.
 *
 * The panel took clicks correctly and the character walked to where the player clicked anyway.
 * The reason is that this client does not learn about the mouse only from messages:
 *
 *     Window.dll   user32.dll   GetKeyState, GetCursorPos
 *
 * UE2 polls the button state each frame. GetKeyState reports the state as of the last message
 * REMOVED from the queue -- and our WndProc runs during dispatch, so by the time we return 0
 * the message has already been taken off the queue and the button already reads as down. The
 * message is consumed and the click still happens. Returning 0 was never going to be enough.
 *
 * So the poll has to be answered too: while the pointer is over something the panel painted,
 * the mouse buttons read as up. Keys are only masked while the panel actually has focus, which
 * is what stops a typed pairing code from also being a string of game hotkeys.
 *
 * Deliberately NOT hooking GetCursorPos. The position is harmless -- nothing in the game moves
 * because the cursor is somewhere -- and lying about it would fight the client's own cursor
 * handling for no benefit. */
/* Defined with the WndProc, which is where the scheme it consults is easiest to read. Declared
 * here because all three keyboard APIs have to give the same answer, and two of them are above
 * it in this file. */
static int panel_hotkey(int vk);
static int panel_action(int vk);

static int panel_owns_input(int vk)
{
    if (synthesising())
        return 0;
    switch (vk) {
    case VK_LBUTTON:
    case VK_RBUTTON:
    case VK_MBUTTON:
        return g_mouse_inside;      /* the panel owns this pixel, so it owns the click */
    default:
        if (keyboard_is_ours())
            return 1;               /* the player is typing into the panel */
        /* And the keys the panel has claimed, even while the GAME has focus. Three APIs read
         * the keyboard in this client and they have to agree: a key masked in DirectInput but
         * visible through GetKeyState is a key the game can still act on, which is exactly the
         * class of bug the note at the top of this file records four of. */
        return panel_hotkey(vk);
    }
}

/* Which of these the client actually uses for the mouse buttons is the question three builds
 * have now guessed at. Logged for the buttons only, first few calls, then silent. */
static void log_poll(const char *api, int vk)
{
    if (g_poll_logged >= 8)
        return;
    if (vk != VK_LBUTTON && vk != VK_RBUTTON && vk != VK_MBUTTON)
        return;
    g_poll_logged++;
    log_line("%s(button %d) asked; inside=%d -> answering %s", api, vk, g_mouse_inside,
             g_mouse_inside ? "UP" : "truthfully");
}

static SHORT WINAPI my_GetKeyState(int vk)
{
    log_poll("GetKeyState", vk);
    if (panel_owns_input(vk))
        return 0;
    return real_GetKeyState(vk);
}

/* Hooking GetKeyState alone was not enough, and the client said so: the panel took the click
 * and the character still walked. NWindow.DLL imports FOUR ways to ask, and answering one of
 * them politely while the other three tell the truth changes nothing.
 *
 *     NWindow.DLL   user32.dll   GetKeyState, GetAsyncKeyState, GetKeyboardState, GetCursorPos
 *
 * GetCursorPos is still deliberately left alone -- position is harmless, nothing in the game
 * happens because the pointer is somewhere. */
static SHORT WINAPI my_GetAsyncKeyState(int vk)
{
    log_poll("GetAsyncKeyState", vk);
    if (panel_owns_input(vk))
        return 0;
    return real_GetAsyncKeyState(vk);
}

/* ---------------------------------------------------------- DirectInput
 *
 * THIS is how the client actually reads the mouse, and it is why two rounds of user32 hooks
 * changed nothing at all:
 *
 *     WinDrv.DLL   dinput8.dll   DirectInput8Create
 *
 * WinDrv is UE2's Windows driver -- the viewport's real input path. DirectInput talks to the
 * device below the window message queue, so a click that our WndProc swallowed and that
 * GetKeyState denied was still sitting in the mouse's own state when the game asked for it.
 *
 * Chained the same way as D3D9, and for the same reason -- no scanning, no addresses:
 *
 *     DirectInput8Create -> IDirectInput8::CreateDevice -> IDirectInputDevice8::GetDeviceState
 *                                                       -> IDirectInputDevice8::GetDeviceData
 *
 * Which device is which is settled at CreateDevice from the GUID, not guessed later from the
 * buffer size: a keyboard's dwOfs is a scan code and overlaps exactly with the mouse button
 * offsets, so a size-based guess would swallow real keystrokes.
 */
#define VT_DI8_CREATEDEVICE     3
#define VT_DIDEV_GETSTATE       9
#define VT_DIDEV_GETDATA       10

#define DI_KIND_MOUSE     1
#define DI_KIND_KEYBOARD  2
#define DI_DEV_MAX        8

/* Byte offsets into DIMOUSESTATE/DIMOUSESTATE2: three LONG axes, then the buttons.
 *
 * THE WHEEL IS AN AXIS, lZ, AND IT IS NOT LIKE THE OTHER TWO. lX and lY report where the
 * pointer moved, which is a fact the game may as well have; the wheel reports an ACTION, and in
 * this client that action is the camera zoom. Leaving it honest while the pointer was over the
 * panel meant a scroll zoomed the camera and scrolled the list at the same time. */
#define DI_MOUSE_WHEEL_AT     8
#define DI_MOUSE_BUTTONS_AT  12
#define DI_MOUSE_STATE_SIZE  16
#define DI_MOUSE_STATE2_SIZE 20
#define DI_KEYBOARD_SIZE    256

#define VT_IUNKNOWN_RELEASE  2
#define VT_DIDEV_GETCAPS     3

typedef HRESULT (WINAPI *PFN_DirectInput8Create)(HINSTANCE, DWORD, REFIID, LPVOID *, LPUNKNOWN);
typedef HRESULT (STDMETHODCALLTYPE *PFN_DI_CreateDevice)(void *, const GUID *, void **, void *);
typedef HRESULT (STDMETHODCALLTYPE *PFN_DI_GetDeviceState)(void *, DWORD, void *);
typedef HRESULT (STDMETHODCALLTYPE *PFN_DI_GetDeviceData)(void *, DWORD, void *, DWORD *, DWORD);
typedef HRESULT (STDMETHODCALLTYPE *PFN_DI_GetCaps)(void *, void *);
typedef ULONG (STDMETHODCALLTYPE *PFN_IUnknown_Release)(void *);

static PFN_DirectInput8Create  real_DirectInput8Create;
static PFN_DI_CreateDevice     real_DI_CreateDevice;
static PFN_DI_GetDeviceState   real_DI_GetDeviceState;
static PFN_DI_GetDeviceData    real_DI_GetDeviceData;

static struct { void *dev; int kind; } g_di_dev[DI_DEV_MAX];

/* Originals PER VTABLE, not one global pair.
 *
 * IDirectInputDevice8A and IDirectInputDevice8W are different classes with different vtables.
 * Patching both while remembering one "original" would send the ANSI device's call to the
 * Unicode implementation, or worse. Learned the hard way: the first bootstrap created an ANSI
 * interface, the client uses the other one, and the hook was installed on a vtable nothing in
 * the game ever called -- which produced exactly zero log lines and looked like the hook
 * silently not working. */
#define DI_VT_MAX 4
static struct di_vtable {
    void **vtbl;
    PFN_DI_GetDeviceState state;
    PFN_DI_GetDeviceData data;
} g_di_vt[DI_VT_MAX];

static struct di_vtable *di_vt_for(void *obj)
{
    void **vtbl = *(void ***)obj;
    int i;

    for (i = 0; i < DI_VT_MAX; i++)
        if (g_di_vt[i].vtbl == vtbl)
            return &g_di_vt[i];
    return NULL;
}

static struct di_vtable *di_vt_claim(void *obj)
{
    void **vtbl = *(void ***)obj;
    int i;

    for (i = 0; i < DI_VT_MAX; i++) {
        if (g_di_vt[i].vtbl == vtbl)
            return &g_di_vt[i];
        if (!g_di_vt[i].vtbl) {
            g_di_vt[i].vtbl = vtbl;
            return &g_di_vt[i];
        }
    }
    return NULL;
}

/* GUID_SysMouse/SysKeyboard and their emulated variants, written out rather than linking
 * dxguid.lib for four constants. Data1 alone distinguishes them within this family. */
static int di_kind_of(const GUID *g)
{
    if (!g || g->Data2 != 0xD5A0 || g->Data3 != 0x11CF)
        return 0;
    switch (g->Data1) {
    case 0x6F1D2B60: case 0x6F1D2B80: case 0x6F1D2B81:
        return DI_KIND_MOUSE;
    case 0x6F1D2B61: case 0x6F1D2B82: case 0x6F1D2B83:
        return DI_KIND_KEYBOARD;
    default:
        return 0;
    }
}

/* Ask the device what it is, for the ones we never saw created.
 *
 * DIDEVCAPS is eleven DWORDs and dwDevType's low byte is the DI8DEVTYPE. Cheap, and it means
 * device identity never depends on having won a race. */
static int di_probe_kind(void *dev)
{
    DWORD caps[11];
    void **vtbl = *(void ***)dev;
    PFN_DI_GetCaps get_caps = (PFN_DI_GetCaps)vtbl[VT_DIDEV_GETCAPS];

    ZeroMemory(caps, sizeof(caps));
    caps[0] = sizeof(caps);
    if (!get_caps || FAILED(get_caps(dev, caps)))
        return 0;
    switch (caps[2] & 0xFF) {
    case 0x12: return DI_KIND_MOUSE;      /* DI8DEVTYPE_MOUSE */
    case 0x13: return DI_KIND_KEYBOARD;   /* DI8DEVTYPE_KEYBOARD */
    default:   return 0;
    }
}

static void di_remember(void *dev, int kind)
{
    int i;

    for (i = 0; i < DI_DEV_MAX; i++) {
        if (g_di_dev[i].dev && g_di_dev[i].dev != dev)
            continue;
        g_di_dev[i].dev = dev;
        g_di_dev[i].kind = kind;
        return;
    }
}

static int di_kind_for(void *dev)
{
    int i, kind;

    for (i = 0; i < DI_DEV_MAX; i++)
        if (g_di_dev[i].dev == dev)
            return g_di_dev[i].kind;

    /* Not one we saw created -- the client made it before we were watching. Ask it. */
    kind = di_probe_kind(dev);
    di_remember(dev, kind);
    return kind;
}

/* Immediate mode: the caller hands us a buffer and we fill it. Blanking the buttons here
 * cannot leave one stuck down, because every read reports the truth as it is now. */
/* Is this DirectInput key one the panel has claimed?
 *
 * THIS IS WHAT MAKES A KEYBIND REAL. Returning 0 from the WndProc does not take a key from this
 * client: TranslateMessage has already queued WM_CHAR by the time we are dispatched, and more
 * to the point the client reads the keyboard through DIRECTINPUT and never consults the message
 * queue for it. So a "swallowed" key reached the game anyway, and our bar and the game's bar
 * both fired -- which is what a bare number row looked like from the player's side.
 *
 * DirectInput speaks SCANCODES, not virtual keys: dwOfs in a buffered event and the index into
 * the 256-byte immediate state are both DIK_* codes. MapVirtualKey translates, and it is the
 * only place these two vocabularies meet.
 *
 * Cheap on purpose. This is called from a path the client polls every frame, so the ordering is
 * deliberate: the scheme check in panel_hotkey rejects almost everything before any translation
 * happens, and only a key that is actually held gets this far in the immediate-state path. */
static int di_key_claimed(DWORD scancode)
{
    UINT vk;

    if (!g_vitals.have || keyboard_is_ours() || synthesising())
        return 0;                      /* nothing claimed before the world, or while typing
                                        * into the panel, or while we are the ones pressing */
    vk = MapVirtualKeyA((UINT)scancode, 1 /* MAPVK_VSC_TO_VK */);
    if (!vk)
        return 0;
    return panel_hotkey((int)vk);
}

static HRESULT STDMETHODCALLTYPE my_DI_GetDeviceState(void *dev, DWORD cb, void *data)
{
    struct di_vtable *vt = di_vt_for(dev);
    const PFN_DI_GetDeviceState original = (vt && vt->state) ? vt->state : real_DI_GetDeviceState;
    const HRESULT hr = original(dev, cb, data);
    const int kind = di_kind_for(dev);

    /* The first few calls, logged: which device, what buffer size, and whether we believe the
     * pointer is ours. Three assumptions meet here and any one of them being wrong looks
     * identical from outside -- a click that reaches the game. */
    if (g_di_logged < 6) {
        g_di_logged++;
        log_line("DI GetDeviceState: kind=%s cb=%u inside=%d hr=0x%08X",
                 kind == DI_KIND_MOUSE ? "mouse" : kind == DI_KIND_KEYBOARD ? "keyboard" : "?",
                 (unsigned int)cb, g_mouse_inside, (unsigned int)hr);
    }

    if (SUCCEEDED(hr) && data) {
        if (kind == DI_KIND_MOUSE && g_mouse_inside && !synthesising() &&
            (cb == DI_MOUSE_STATE_SIZE || cb == DI_MOUSE_STATE2_SIZE)) {
            /* The wheel AND the buttons. lX and lY stay honest -- nothing in the game happens
             * because the pointer moved, and blanking them would fight the client's own cursor
             * -- but lZ is the camera zoom, and it sits directly before the buttons, so one
             * range covers both. */
            ZeroMemory((BYTE *)data + DI_MOUSE_WHEEL_AT, cb - DI_MOUSE_WHEEL_AT);
        } else if (kind == DI_KIND_KEYBOARD && keyboard_is_ours() && !synthesising() &&
                   cb == DI_KEYBOARD_SIZE) {
            ZeroMemory(data, cb);
        } else if (kind == DI_KIND_KEYBOARD && cb == DI_KEYBOARD_SIZE) {
            /* The panel has focus in the branch above and takes everything. Here the GAME has
             * focus and takes everything EXCEPT the keys the panel has claimed -- which is the
             * ordinary case, and the one that makes an action bar key belong to us.
             *
             * Only bytes that are set are tested, so a keyboard at rest costs one pass and no
             * translations at all. */
            BYTE *keys = (BYTE *)data;
            DWORD k;
            for (k = 0; k < DI_KEYBOARD_SIZE; k++) {
                if ((keys[k] & 0x80) && di_key_claimed(k))
                    keys[k] = 0;
            }
        }
    }
    return hr;
}

/* Buffered mode: a queue of events. Here the press is dropped and the RELEASE is not.
 *
 * Deliberate, and the asymmetry matters: swallowing a button-up would leave the game holding a
 * button forever if the player pressed outside the panel and released over it. Dropping only
 * the press means the game can never start an action from a click that belongs to us, and can
 * always finish one that does not. */
static HRESULT STDMETHODCALLTYPE my_DI_GetDeviceData(void *dev, DWORD cbObj, void *rgdod,
                                                     DWORD *inout, DWORD flags)
{
    struct di_vtable *vt = di_vt_for(dev);
    const PFN_DI_GetDeviceData original = (vt && vt->data) ? vt->data : real_DI_GetDeviceData;
    const HRESULT hr = original(dev, cbObj, rgdod, inout, flags);
    const int kind = di_kind_for(dev);
    const int mask_raw = (kind == DI_KIND_MOUSE) ? g_mouse_inside
                   : (kind == DI_KIND_KEYBOARD) ? keyboard_is_ours() : 0;
    const int mask = mask_raw && !synthesising();

    if (g_di_logged < 6 && inout && *inout) {
        g_di_logged++;
        log_line("DI GetDeviceData: kind=%s cbObj=%u events=%u flags=%u inside=%d",
                 kind == DI_KIND_MOUSE ? "mouse" : kind == DI_KIND_KEYBOARD ? "keyboard" : "?",
                 (unsigned int)cbObj, (unsigned int)*inout, (unsigned int)flags, g_mouse_inside);
    }

    /* DIGDD_PEEK leaves the events in the queue, so filtering a peek would only hide them from
     * a caller that is about to read them again for real. */
    /* Note the condition. It used to require `mask`, which is only true while the PANEL has
     * focus -- so the per-key filter below would never have run in the case it exists for, with
     * the game focused and a bar key pressed. The blanket mask is now one reason to look at the
     * events rather than the only one. */
    if (SUCCEEDED(hr) && (mask || kind == DI_KIND_KEYBOARD) &&
        rgdod && inout && *inout && cbObj >= 8 && !(flags & 1)) {
        const DWORD count = *inout;
        DWORD i, kept = 0;

        for (i = 0; i < count; i++) {
            const BYTE *src = (const BYTE *)rgdod + (size_t)i * cbObj;
            const DWORD ofs = *(const DWORD *)src;
            const DWORD value = *(const DWORD *)(src + 4);
            int drop;

            if (kind == DI_KIND_MOUSE)
                /* The buffered queue carries the wheel too, as an event at lZ's offset, and
                 * dropping it only from the immediate state would leave whichever path this
                 * client happens to read still zooming. */
                drop = (ofs == DI_MOUSE_WHEEL_AT) ||
                       ((ofs >= DI_MOUSE_BUTTONS_AT) && ((value & 0x80) != 0));
            else
                drop = mask && ((value & 0x80) != 0);   /* key down, panel focused */

            /* The PRESS of a claimed key, and only the press -- the same asymmetry as the
             * mouse above and for the same reason: swallowing a release would leave the game
             * believing the key is still held. Dropping the press means it can never start an
             * action from a key that is ours. */
            if (!drop && kind == DI_KIND_KEYBOARD && (value & 0x80) && di_key_claimed(ofs)) {
                drop = 1;
                if (g_claim_logged < 8) {
                    g_claim_logged++;
                    log_line("took DIK 0x%02X from the game (vk 0x%02X)", (unsigned int)ofs,
                             MapVirtualKeyA((UINT)ofs, 1));
                }
            }

            if (drop)
                continue;
            if (kept != i)
                memmove((BYTE *)rgdod + (size_t)kept * cbObj, src, cbObj);
            kept++;
        }
        *inout = kept;
    }
    return hr;
}

static HRESULT STDMETHODCALLTYPE my_DI_CreateDevice(void *self, const GUID *rguid, void **out,
                                                    void *unk)
{
    const HRESULT hr = real_DI_CreateDevice(self, rguid, out, unk);

    if (SUCCEEDED(hr) && out && *out) {
        const int kind = di_kind_of(rguid);

        di_remember(*out, kind);

        /* One vtable per class, shared by every device of it -- so this patches the mouse and
         * the keyboard at once, and hook_vtable_once keeps the second call from recording our
         * own function as the original. */
        if (hook_vtable_once(*out, VT_DIDEV_GETSTATE, my_DI_GetDeviceState,
                             (void **)&real_DI_GetDeviceState))
            log_line("DirectInput GetDeviceState hooked");
        if (hook_vtable_once(*out, VT_DIDEV_GETDATA, my_DI_GetDeviceData,
                             (void **)&real_DI_GetDeviceData))
            log_line("DirectInput GetDeviceData hooked");
        log_line("DirectInput device created: %s",
                 kind == DI_KIND_MOUSE ? "mouse" :
                 kind == DI_KIND_KEYBOARD ? "keyboard" : "other (left alone)");
    }
    return hr;
}

static HRESULT WINAPI my_DirectInput8Create(HINSTANCE inst, DWORD version, REFIID riid,
                                            LPVOID *out, LPUNKNOWN outer)
{
    const HRESULT hr = real_DirectInput8Create(inst, version, riid, out, outer);

    if (SUCCEEDED(hr) && out && *out) {
        if (hook_vtable_once(*out, VT_DI8_CREATEDEVICE, my_DI_CreateDevice,
                             (void **)&real_DI_CreateDevice))
            log_line("DirectInput8Create intercepted; CreateDevice hooked");
    }
    return hr;
}

/* Reach the DirectInput vtables WITHOUT having to catch the client creating anything.
 *
 * The import hook above only works if we patch WinDrv's table before it calls. We did not:
 * WinDrv.DLL is loaded at runtime and had already built its devices by the time the module
 * watcher noticed it two seconds in. The hook installed, was never called, and the panel went
 * on losing clicks -- a race we would keep losing on a fast machine and win on a slow one,
 * which is the worst kind of fix.
 *
 * So take the vtable from objects of our OWN. Every DirectInput object of a class shares one
 * vtable, exactly like D3D9, so patching ours patches the client's -- including devices that
 * existed long before this code ran. Create them, patch, release; the patch outlives them.
 *
 * This is the same move as reaching the swap chain through our own device, and it is the
 * general answer to "we were not there when it happened". */
static int g_di_bootstrapped;

static void di_bootstrap_iid(const GUID *iid, const char *label)
{
    static const GUID guid_mouse = { 0x6F1D2B60, 0xD5A0, 0x11CF,
                                     { 0xBF, 0xC7, 0x44, 0x45, 0x53, 0x54, 0x00, 0x00 } };
    static const GUID guid_keyboard = { 0x6F1D2B61, 0xD5A0, 0x11CF,
                                        { 0xBF, 0xC7, 0x44, 0x45, 0x53, 0x54, 0x00, 0x00 } };
    const GUID *wanted[2];
    HMODULE dinput;
    PFN_DirectInput8Create create;
    void *di8 = NULL;
    int i;

    dinput = GetModuleHandleA("dinput8.dll");
    if (!dinput)
        return;
    create = (PFN_DirectInput8Create)GetProcAddress(dinput, "DirectInput8Create");
    if (!create)
        return;
    if (FAILED(create(GetModuleHandleA(NULL), 0x0800, iid, (void **)&di8, NULL)) || !di8) {
        log_line("DirectInput bootstrap: %s interface unavailable", label);
        return;
    }

    if (hook_vtable_once(di8, VT_DI8_CREATEDEVICE, my_DI_CreateDevice,
                         (void **)&real_DI_CreateDevice))
        log_line("DirectInput CreateDevice hooked (%s, through an instance of our own)", label);

    /* Mouse and keyboard separately: they are not guaranteed to share one implementation
     * class, and hooking only the mouse's would leave typing leaking into the game. */
    wanted[0] = &guid_mouse;
    wanted[1] = &guid_keyboard;
    for (i = 0; i < 2; i++) {
        void *dev = NULL;
        struct di_vtable *vt;

        /* real_ rather than the vtable, so this does not re-enter our own CreateDevice hook. */
        if (FAILED(real_DI_CreateDevice(di8, wanted[i], &dev, NULL)) || !dev)
            continue;
        vt = di_vt_claim(dev);
        if (vt) {
            if (hook_vtable_once(dev, VT_DIDEV_GETSTATE, my_DI_GetDeviceState,
                                 (void **)&vt->state))
                log_line("DirectInput GetDeviceState hooked (%s %s)", label,
                         i ? "keyboard" : "mouse");
            if (hook_vtable_once(dev, VT_DIDEV_GETDATA, my_DI_GetDeviceData,
                                 (void **)&vt->data))
                log_line("DirectInput GetDeviceData hooked (%s %s)", label,
                         i ? "keyboard" : "mouse");
            if (!real_DI_GetDeviceState) real_DI_GetDeviceState = vt->state;
            if (!real_DI_GetDeviceData) real_DI_GetDeviceData = vt->data;
        }
        ((PFN_IUnknown_Release)(*(void ***)dev)[VT_IUNKNOWN_RELEASE])(dev);
    }
    ((PFN_IUnknown_Release)(*(void ***)di8)[VT_IUNKNOWN_RELEASE])(di8);
}

/* BOTH interface flavours. The client picks one and we cannot see which; covering only the
 * ANSI one is why the last build hooked a vtable the game never called. */
static void di_bootstrap(void)
{
    static const GUID iid_di8a = { 0xBF798030, 0x483A, 0x4DA2,
                                   { 0xAA, 0x99, 0x5D, 0x64, 0xED, 0x36, 0x97, 0x00 } };
    static const GUID iid_di8w = { 0xBF798031, 0x483A, 0x4DA2,
                                   { 0xAA, 0x99, 0x5D, 0x64, 0xED, 0x36, 0x97, 0x00 } };

    if (g_di_bootstrapped)
        return;
    if (!GetModuleHandleA("dinput8.dll"))
        return;                     /* the client has not loaded it yet; try again next tick */
    g_di_bootstrapped = 1;
    di_bootstrap_iid(&iid_di8a, "ANSI");
    di_bootstrap_iid(&iid_di8w, "Unicode");
}

/* The bulk read: 256 entries, high bit set means down. Same answer, applied to the array. */
static BOOL WINAPI my_GetKeyboardState(PBYTE state)
{
    const BOOL ok = real_GetKeyboardState(state);

    /* WHEN is this called, rather than how often?
     *
     * A client normally reads the keyboard for gameplay through DirectInput and only reaches
     * for GetKeyboardState when it has to turn keystrokes into TEXT -- which is exactly the
     * state we cannot otherwise observe. If these lines cluster around the player typing, it is
     * the signal the whole keybind problem needs; if they appear constantly, it is not, and the
     * idea dies here for the price of a log line.
     *
     * Logged on RESUMING after a quiet second, not per call: a per-call log of something polled
     * every frame tells you nothing except that the game is running. */
    {
        const DWORD now = GetTickCount();
        if (g_kbs_last == 0 || (now - g_kbs_last) > 1000u) {
            if (g_poll_logged < 15) {
                g_poll_logged++;
                log_line("GetKeyboardState resumed after %ums quiet (focus=%d)",
                         g_kbs_last ? (unsigned int)(now - g_kbs_last) : 0u, g_focus);
            }
        }
        g_kbs_last = now;
    }
    if (ok && state && !synthesising()) {
        int i;
        if (g_mouse_inside) {
            state[VK_LBUTTON] = 0;
            state[VK_RBUTTON] = 0;
            state[VK_MBUTTON] = 0;
        }
        if (keyboard_is_ours()) {
            for (i = 0; i < 256; i++) {
                if (i == VK_LBUTTON || i == VK_RBUTTON || i == VK_MBUTTON)
                    continue;       /* the pointer decides those, not the keyboard focus */
                state[i] = 0;
            }
        }
    }
    return ok;
}

/* ------------------------------------------------------------- keybinds
 *
 * Whether a key is ours is answered HERE rather than in the page because SWALLOWING IS
 * SYNCHRONOUS: the key either reaches the game or it does not, and that decision cannot wait
 * for a round trip. The page owns the table and the editor; this owns the answer. */
/* Could this key put a character in a text field if the game got it?
 *
 * The whole text-collision problem is about exactly these keys and no others. A letter, a digit
 * or a punctuation key typed into the chat line or a shop's quantity box is indistinguishable
 * from the same key pressed to cast, and the client does not expose which of the two it means.
 * F keys, Insert, Home and the rest produce nothing, so the question never arises for them.
 *
 * Modifiers are handled by the caller, not here: Alt+1 cannot be typed either, whatever the 1
 * on its own could do. */
static int key_types_text(int vk)
{
    if (vk >= '0' && vk <= '9')
        return 1;
    if (vk >= 'A' && vk <= 'Z')
        return 1;
    if (vk >= VK_NUMPAD0 && vk <= VK_DIVIDE)
        return 1;
    /* TAB PUTS NO CHARACTER ANYWHERE, and is here anyway.
     *
     * It is the first BARE key we ship a default for -- the inventory, because that is what Tab
     * opens in this game -- and everything else in this list earns its place by producing a
     * character. Tab earns its place the other way: it is what a player presses to leave a field
     * they are typing in, so taking it while the chat line is open is the same mistake as taking
     * a letter, arriving from the opposite direction. The gate this feeds is really "might this
     * key be meant for whatever has the keyboard", and for Tab the answer is yes. */
    return vk == VK_TAB ||
           vk == VK_OEM_1 || vk == VK_OEM_2 || vk == VK_OEM_3 || vk == VK_OEM_4 ||
           vk == VK_OEM_5 || vk == VK_OEM_6 || vk == VK_OEM_7 ||
           vk == VK_OEM_PLUS || vk == VK_OEM_MINUS || vk == VK_OEM_COMMA ||
           vk == VK_OEM_PERIOD || vk == VK_SPACE;
}

/* Whether a key that CAN be typed is safe to take right now.
 *
 * Three tests, all saying the same thing from different evidence: something in the game has the
 * keyboard, so a key that can be typed probably is being.
 *
 * RECENTLY TYPED TEXT, whether or not we saw the field open. The chat tracking is right about
 * every Enter and blind to everything else: a chat box focused with the mouse, a shop's
 * quantity field clicked into, a click away that ends the edit. A LETTER is evidence the
 * tracking cannot fake -- nothing in the game's own hotkeys produces one while playing, and
 * almost every piece of typing has letters mixed among the digits ("buy 3 soulshots" has
 * eleven). Short on purpose: it has to outlast the gap between two keystrokes, not the gap
 * between typing and fighting.
 *
 * A SHOP OR DIALOG on screen, bounded at a minute so that a window closed in some way we cannot
 * see -- and there is always one -- cannot leave the bar refusing forever, which is a worse
 * failure than the occasional missed cast.
 *
 * THE PLAYER'S OWN ENTER, which is how enter-mode players actually open chat, and which cannot
 * see a chat box focused with the MOUSE. That case produces no key and no packet and has
 * nothing left to read, which is why a key that cannot be typed is worth more here than any
 * amount of tracking. The keybind editor says so next to every key it warns about. */
static int panel_text_safe(void)
{
    if (g_typed_at && (GetTickCount() - g_typed_at) < 1200u)
        return 0;
    if (g_modal_at && (GetTickCount() - g_modal_at) < 60000u)
        return 0;
    return !g_chat_open;
}

/* WHAT THIS KEY MEANS TO THE PANEL, or -1 for a key that is not ours.
 *
 * There is no scheme here any more and no key codes written into this file. The page holds the
 * player's table and pushes it down; this walks it. Twenty entries on a key press is nothing,
 * and it is only reached for a key that is actually down.
 *
 * The result is an ACTION, not a slot: an id below L2CHILL_ACT_SLOTS is that slot of the keyed
 * row, and anything above it is a panel action the page carries out. */
static int panel_action(int vk)
{
    unsigned int mods = 0, a;
    int loose = -1;

    /* NOT UNTIL THE CHARACTER IS IN THE WORLD. This took a password field apart: at the login
     * screen the bar keys were live, so typing a digit into a password had it taken by an
     * action bar that had nothing on it and nothing to act on -- and the field got it wrong.
     *
     * There is no state before EnterWorld in which a HUD keybind means anything: no skills, no
     * bar, no character. Gating on the vitals is gating on the one fact that says the panel has
     * something to be a keybind FOR.
     *
     * The wider lesson is the one that matters: a hook that decides what to do with a key must
     * be sure it is being asked about the situation it was written for. This one assumed a
     * player standing in the world because that is where I was testing. */
    if (!g_vitals.have || !g_frame)
        return -1;

    if (GetKeyState(VK_MENU) & 0x8000)
        mods |= L2CHILL_MOD_ALT;
    if (GetKeyState(VK_CONTROL) & 0x8000)
        mods |= L2CHILL_MOD_CTRL;
    if (GetKeyState(VK_SHIFT) & 0x8000)
        mods |= L2CHILL_MOD_SHIFT;

    for (a = 0; a < L2CHILL_ACT_MAX; a++) {
        const unsigned short bvk = g_frame->binds[a].vk;
        if (!bvk || bvk != (unsigned short)vk)
            continue;
        if (g_frame->binds[a].mods == mods) {
            loose = (int)a;
            break;
        }
        /* A BARE BIND STILL FIRES WITH A MODIFIER HELD, but only if nothing wanted that exact
         * combination. Ctrl is held constantly in this game -- it is force-attack -- and a
         * player who bound F1 to a nuke means F1 while fighting, not F1 while standing still.
         * Requiring an exact match would have made every bare bind fail at the moment it is
         * most wanted, which reads as the bar being unreliable.
         *
         * Safe because the exact pass runs to completion first: if some action had claimed this
         * key WITH these modifiers, the branch above would have taken it. The fallback can
         * never take a press away from a more specific bind. */
        if (!g_frame->binds[a].mods && loose < 0)
            loose = (int)a;
    }
    if (loose < 0)
        return -1;

    /* Everything below is about ONE case: a bare key that can also be typed. A bind carrying a
     * modifier is enough on its own -- Alt+1 is not text in any field -- and so is a key that
     * produces no character. */
    if (mods || !key_types_text(vk))
        return loose;
    return panel_text_safe() ? loose : -1;
}

/* Is Alt physically down, asked in a way that cannot come back here.
 *
 * The unhooked function pointer first, because GetAsyncKeyState is one of the three keyboard
 * APIs this DLL patches and the module walk does not exclude our own image. If our import table
 * is ever patched too, a plain call from here would land in my_GetAsyncKeyState, which asks
 * panel_owns_input, which asks panel_hotkey, which asks this -- and the stack ends in the
 * client's render thread. The guard is the belt to that brace: cheap, and it makes the recursion
 * impossible rather than merely unlikely.
 *
 * ASYNC rather than GetKeyState because this is called from the DirectInput poll as well as from
 * the WndProc. GetKeyState reports the state as of the last message that thread removed from
 * its queue, which is the right answer during dispatch and a stale one during a poll. */
static int alt_is_down(void)
{
    static int busy;
    int down;

    if (busy)
        return 0;
    busy = 1;
    down = ((real_GetAsyncKeyState ? real_GetAsyncKeyState : GetAsyncKeyState)(VK_MENU)
            & 0x8000) != 0;
    busy = 0;
    return down;
}

/* Does this press open one of the client windows the panel has retired?
 *
 * WHY THIS IS NOT IN THE WNDPROC, which is where I put it first and where it did nothing. The
 * note above di_key_claimed says it plainly: this client reads its keyboard through DIRECTINPUT
 * and never consults the message queue for it, so returning 0 from a WndProc does not take a key
 * away from the game. Alt+I was swallowed exactly as intended and the status window opened
 * anyway -- WindowsInfo.ini recorded it clamped back to 0,429 while every window that was NOT
 * shown stayed parked at -20000, which is what proved the press had got through.
 *
 * So it is folded into panel_hotkey instead, and that is the whole point: panel_hotkey is what
 * all three keyboard APIs consult, and the comment at panel_owns_input insists they agree. A key
 * masked in DirectInput but visible through GetKeyState is a key the game can still act on.
 *
 * ONE ENTRY, DELIBERATELY. The client's UI keys are compiled into interface.u and there is no
 * list of them anywhere we can read -- user.ini decrypts to nothing but the stock Unreal
 * aliases. So this grows from evidence: the "client key:" lines name every Alt, Ctrl and
 * function key the client receives, and WindowsInfo.ini names every retired window that was
 * shown despite being parked. Between them a reachable window is one line here rather than a
 * guess at Alt+B and Alt+K, either of which might be a key for something we have not replaced.
 *
 * The modifier is part of the match: plain I is a letter somebody may be typing into chat. */
static int retired_window_key(int vk)
{
    /* Alt+I -- MainWnd, the tabbed status window, and the stray collapse arrow that is its
     * title bar. The panel's character sheet replaces it. */
    if (vk == 'I' && alt_is_down())
        return 1;
    return 0;
}

static int panel_hotkey(int vk)
{
    return panel_action(vk) >= 0 || retired_window_key(vk);
}

static LRESULT CALLBACK my_wndproc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp)
{
    int sx, sy, px, py, inside;

    /* BREADCRUMBS FOR THE MODE CHANGE, because the exception machinery is not catching this
     * one: the process dies with no first-chance exception at all, which is what a fail-fast
     * looks like -- the heap manager detecting corruption raises one, and it bypasses vectored
     * handlers entirely. So instead of asking where it faulted, this asks what we were doing.
     *
     * These four are the messages a fullscreen/windowed switch produces. Seeing one also turns
     * on the watcher's own breadcrumbs, so the last line in the log says whether we died inside
     * the module walk. */
    /* WM_ACTIVATEAPP IS NOT A MODE CHANGE, and treating it as one was a bad trade.
     *
     * It fires every time the game loses or gains focus -- every alt-tab, every click on
     * another window -- so arming the stand-down on it made the whole HUD disappear whenever the
     * player looked away. The window was three seconds then, which is what made it unmissable;
     * it is 900 ms now (see mode_change_in_flight), and arming it here would still be wrong. That
     * is a far worse bug than the one it was helping to find, and it was mine.
     *
     * What actually precedes a mode switch is Alt+Enter, a display change, or a WM_SIZE that
     * really changes the size. A restore from minimised also sends WM_SIZE with the same
     * dimensions as before, which is why the size is compared rather than trusted. */
    {
        int armed = 0;
        if (msg == WM_DISPLAYCHANGE || (msg == WM_SYSKEYDOWN && wp == VK_RETURN)) {
            armed = 1;
        } else if (msg == WM_SIZE) {
            const int cx = (int)(short)LOWORD(lp), cy = (int)(short)HIWORD(lp);
            if (cx > 0 && cy > 0 && (cx != g_last_cx || cy != g_last_cy)) {
                g_last_cx = cx;
                g_last_cy = cy;
                armed = 1;
            }
        }
        if (armed) {
            g_mode_change_seen = 1;
            g_mode_change_at = GetTickCount();
            if (g_modemsg_logged < 24) {
                g_modemsg_logged++;
                log_line("window msg 0x%04X wp=%u lp=%p -- mode change in flight",
                         msg, (unsigned int)wp, (void *)lp);
            }
        }
    }

    switch (msg) {
    case WM_MOUSEMOVE:
    case WM_LBUTTONDOWN: case WM_LBUTTONUP:
    case WM_RBUTTONDOWN: case WM_RBUTTONUP:
    case WM_MBUTTONDOWN: case WM_MBUTTONUP:
        sx = GET_X_LPARAM(lp);
        sy = GET_Y_LPARAM(lp);
        /* 0 not ours, 1 ours and interactive, 2 painted but display-only. */
        inside = panel_hit(sx, sy, &px, &py);

        if (msg == WM_LBUTTONDOWN || msg == WM_RBUTTONDOWN || msg == WM_MBUTTONDOWN) {
            /* The assumption everything else rests on. If this says the panel does not own a
             * click that visibly landed on it, no amount of input hooking will help -- every
             * mask below is gated on exactly this answer. */
            /* 40, up from 8. Eight was enough while this only answered "does passthrough work";
             * it is not enough to MEASURE with, and the Options position is measured by clicking
             * and reading the coordinate back out of here. */
            if (g_click_logged < 40) {
                g_click_logged++;
                log_line("click at %d,%d -> panel %s (seq %u, texture %s)", sx, sy,
                         inside == 1 ? "OWNS it" : inside == 2 ? "painted it but passes it on"
                                                               : "does NOT own it",
                         g_last_seq, g_texture ? "yes" : "no");
            }
            /* Clicking away from the panel gives the keyboard back to the game -- and a
             * display-only region counts as away, because nothing there can be typed into. */
            if (g_focus != (inside == 1)) {
                g_focus = (inside == 1);
                push_input(L2CHILL_IN_FOCUS, 0, 0, 0, g_focus, 0);
            }
        }

        /* A CLICK THAT REACHES THE GAME ENDS ANY EDIT, and this is what stops the chat state
         * sticking. The tracking follows Enter and cannot see the line being left with the
         * mouse -- so it stayed OPEN, and the action bar refused every key from then on. That
         * is the failure that reads as "I typed something and now my skills do not work".
         *
         * Clicking the chat BOX also reaches the game and will clear this wrongly. That error
         * repairs itself the moment the player types a letter, which is the whole point of
         * having two signals rather than a better one. */
        if (msg == WM_LBUTTONDOWN || msg == WM_RBUTTONDOWN)
            g_chat_open = 0;

        if (!inside) {
            g_mouse_inside = 0;
            if (g_mouse_on_page) {
                g_mouse_on_page = 0;
                push_input(L2CHILL_IN_MOUSE_LEAVE, 0, 0, 0, 0, 0);
            }
            break;                      /* not ours -- let the game have it */
        }

        /* The page is told where the cursor is even over a display-only region. That is what
         * makes a tooltip possible on something you can still click through: hovering is not
         * an action, so both sides can have the movement. */
        if (msg == WM_MOUSEMOVE) {
            g_mouse_on_page = 1;
            push_input(L2CHILL_IN_MOUSE_MOVE, px, py, 0, 0, 0);
        }

        if (inside == 2) {
            /* Display-only: the panel must NOT mask the game's own mouse reads, or the click
             * we are deliberately passing on would be swallowed by the masks instead. */
            g_mouse_inside = 0;
            break;                      /* and the game gets the message itself */
        }

        g_mouse_inside = 1;
        if (msg != WM_MOUSEMOVE) {
            int button = (msg == WM_RBUTTONDOWN || msg == WM_RBUTTONUP) ? 2
                       : (msg == WM_MBUTTONDOWN || msg == WM_MBUTTONUP) ? 1 : 0;
            int up = (msg == WM_LBUTTONUP || msg == WM_RBUTTONUP || msg == WM_MBUTTONUP);
            push_input(up ? L2CHILL_IN_MOUSE_UP : L2CHILL_IN_MOUSE_DOWN, px, py, button, 0, 0);
        }
        return 0;

    case WM_MOUSEWHEEL:
        /* Wheel arrives in SCREEN coordinates, unlike the other mouse messages. */
        {
            POINT pt;
            pt.x = GET_X_LPARAM(lp);
            pt.y = GET_Y_LPARAM(lp);
            ScreenToClient(hwnd, &pt);
            if (panel_hit(pt.x, pt.y, &px, &py) != 1)
                break;      /* not ours, or display-only: scrolling belongs to the game */
            push_input(L2CHILL_IN_MOUSE_WHEEL, px, py, 0, GET_WHEEL_DELTA_WPARAM(wp), 0);
        }
        return 0;

    /* Keys WE produced must reach the GAME, not the panel. They arrive here first, and
     * forwarding them to the browser while the panel holds focus would swallow them just as
     * surely as the polls did -- the client would have typed into the panel's own page. */
    case WM_KEYDOWN: case WM_SYSKEYDOWN:
        /* WHICH KEYS THE CLIENT ITSELF SEES, logged for the first few presses.
         *
         * This exists to answer one question by measurement rather than by guessing at it: which
         * key opens the client's own Options dialog. That window is pure UnrealScript -- no
         * packet, and no binding in any config we can read, because the UI keys live compiled
         * inside interface.u. Guessing produced Alt+O, which is wrong.
         *
         * So: open Options by hand, read the log, and the answer is the last line before it
         * appeared. Bounded to 40 presses so it can never become noise, and it reports the
         * modifier state because Alt+letter and letter are different keys to this client.
         */
        if (!(lp & 0x40000000) && g_keylog_seen < 60) {
            const int alt  = (GetKeyState(VK_MENU)    & 0x8000) != 0;
            const int ctrl = (GetKeyState(VK_CONTROL) & 0x8000) != 0;
            const int fkey = ((unsigned int)wp >= VK_F1 && (unsigned int)wp <= VK_F12);
            /* ONLY THE KEYS A WINDOW SHORTCUT COULD BE. The first version logged every press and
             * spent its whole budget on somebody typing in chat -- 28 lines of letters and not
             * one of them a candidate. A UI shortcut in this client is Alt or Ctrl held, or a
             * function key; plain letters go to the chat line. */
            if (alt || ctrl || fkey) {
                g_keylog_seen++;
                log_line("client key: vk 0x%02X%s%s%s%s",
                         (unsigned int)wp,
                         alt ? " ALT" : "", ctrl ? " CTRL" : "",
                         (GetKeyState(VK_SHIFT) & 0x8000) ? " SHIFT" : "",
                         keyboard_is_ours() ? " (panel has focus)" : "");
            }
        }

        /* PANEL HOTKEYS -- whatever the player bound them to.
         *
         * Swallowed rather than passed on, so the game does not also act on them, which is the
         * whole point of a keybind that belongs to us. Whether a given key is safe to take is
         * panel_action's question and not this one's.
         *
         * WM_SYSKEYDOWN rather than WM_KEYDOWN is what Alt+letter actually arrives as, and
         * matching only the latter is a quiet way to have this never fire at all. */
        /* AUTO-REPEAT IS NOT A SECOND PRESS -- bit 30 of lParam marks it, exactly as the chat
         * tracking 80 lines below has tested since b30fedc0. This branch never did, which was
         * survivable while a slot could only cast: the server's reuse delay absorbed the extra
         * presses. It stopped being survivable when a slot could hold an ITEM. Holding the key
         * drinks the stack at the repeat rate, and with two of the same sword it oscillates,
         * because find_item_object deliberately prefers the unequipped copy -- equip A, equip B,
         * equip A. */
        if (!keyboard_is_ours() && !synthesising() && !(lp & 0x40000000) &&
            (g_act_down = panel_action((int)wp)) >= 0) {
            /* CAST FROM HERE, without asking the page.
             *
             * The round trip was DLL -> host -> page -> host -> DLL with a 10 Hz poll in the
             * middle, which measured as a clear delay next to the client's own bar. The page
             * pushes its bindings down when they change, so the only thing left to do on a key
             * press is look one up and queue the packet. */
            if ((unsigned int)g_act_down < L2CHILL_ACT_SLOTS && g_frame &&
                g_frame->bar_slot[g_act_down] && can_inject()) {
                unsigned int bound = g_frame->bar_slot[g_act_down];
                int sent;
                bridge_lock();              /* build + send under the lock (the network thread pumps) */
                if (g_inject_len > 0)
                    bridge_kick();          /* a packet still waiting goes first */
                if (g_inject_len > 0) {
                    sent = 0;               /* still blocked: let the key through, nothing overwritten */
                } else if (bound & L2CHILL_BAR_MACRO) {
                    /* A MACRO IS THE PAGE'S TO RUN. There is no "run macro" request -- the
                     * client replays the lines one at a time -- so this declines and lets the
                     * key fall through to the page, which is where the replay lives. Declining
                     * is the whole job; without it the branch below would have asked the server
                     * to cast skill 0x40000|id. */
                    sent = 0;
                } else if (bound & L2CHILL_BAR_ACTION) {
                    /* Attack, sit, a social -- a thing the character DOES, with no id of its
                     * own on either side. Checked before BAR_ITEM because the two flags are
                     * independent bits and testing the item one first would read an action as
                     * an item with a very large id. */
                    sent = queue_bar_action(bound & ~L2CHILL_BAR_ACTION);
                } else if (bound & L2CHILL_BAR_ITEM) {
                    /* The slot names an ITEM id; UseItem takes an OBJECT id. Resolved here, at
                     * the press, because object ids are per session and a bind that stored one
                     * would be dead after the next login with nothing to say so. */
                    unsigned int obj = find_item_object(bound & ~L2CHILL_BAR_ITEM);
                    sent = obj && queue_use_item(obj);
                } else {
                    sent = queue_use_skill(bound);
                }
                if (sent)
                    bridge_kick();          /* now, not when the client next speaks */
                bridge_unlock();
                if (sent) {
                    if (g_hotkey_logged < 12) {
                        g_hotkey_logged++;
                        /* WHICH KEY produced which slot. Without the vk this line says a slot
                         * fired and nothing about why, which is unanswerable when the report is
                         * "the wrong slot fired". Slots here are 0-based; the Keys tab labels
                         * them from 1, so slot 2 below is "Slot 3" on screen. */
                        log_line("hotkey: vk 0x%02X -> slot %d -> %s %u, straight to the wire",
                                 (unsigned int)wp, g_act_down,
                                 (bound & L2CHILL_BAR_ACTION) ? "action" :
                                 (bound & L2CHILL_BAR_ITEM) ? "item" : "skill",
                                 bound & ~(L2CHILL_BAR_ACTION | L2CHILL_BAR_ITEM));
                    }
                    return 0;
                }
            }

            /* Windows, empty slots, and anything the bridge cannot carry: the page decides. */
            if (g_frame) {
                g_frame->hotkey = (unsigned int)g_act_down;
                MemoryBarrier();     /* the action is in place before the counter exposes it */
                g_frame->hotkey_seq++;
            }
            if (g_hotkey_logged < 12) {
                g_hotkey_logged++;
                log_line("hotkey: vk 0x%02X taken -> action %d (chat %s)", (unsigned int)wp,
                         g_act_down, g_chat_open ? "OPEN" : "closed");
            }
            return 0;
        }

        /* KEYS THAT OPEN A WINDOW THE PANEL HAS REPLACED.
         *
         * Taken AFTER the player's own bindings above have had their chance, so binding Alt+I to
         * something in the Keys tab still wins. If nothing is bound the key now does nothing at
         * all, which is the honest result: the window it used to open is gone.
         *
         * THIS BRANCH ALONE IS NOT THE FIX and never could be -- see retired_window_key, which
         * is also consulted from the DirectInput paths, where this client actually reads its
         * keyboard. It is here so the message queue agrees with them rather than handing the
         * page a press the game has already been denied. */
        if (!keyboard_is_ours() && !synthesising() && retired_window_key((int)wp))
            return 0;

        /* Watch the player's own Enter and Escape, so we know whether the CHAT LINE IS OPEN.
         *
         * This is the difference between a skill button that works and one that works most of
         * the time. Our commands are typed, and typing starts by pressing Enter to open the
         * chat line -- but if the player is already typing, that same Enter SENDS what they
         * had, chat closes, and the "/useskill ..." that follows is delivered to the game as
         * hotkeys instead. Random slots fire and the skill does not.
         *
         * Tracked from the messages the GAME receives: ours are excluded by synthesising(),
         * and anything going to the panel is not chat. If the state ever drifts the cost is one
         * failed cast, which is what happens today on every attempt. */
        /* AUTO-REPEAT IS NOT A SECOND PRESS. Bit 30 of lParam is set when the key is a repeat,
         * and WM_KEYDOWN repeats for as long as a key is held -- so an Enter held even briefly
         * arrives dozens of times. Toggling on each one leaves the state right or wrong
         * depending on how long the player leant on the key, which is indistinguishable from
         * the tracking being unreliable in principle. It is not; it was being told the same
         * press over and over.
         *
         * Escape is idempotent so it does not care, but it is filtered with the same test
         * rather than left as an exception to explain later. */
        /* Does Enter reach us at all? Every hotkey line so far has said "chat closed", including
         * while the player was demonstrably typing, and there are two ways that happens: the
         * message never arrives, or it arrives and the toggle is skipped. Those need different
         * fixes and look identical from the outside, so this says which. */
        if (g_enter_logged < 10 && (wp == VK_RETURN || wp == VK_ESCAPE)) {
            g_enter_logged++;
            log_line("key vk 0x%02X seen: focus=%d synth=%d repeat=%d chat was %s",
                     (unsigned int)wp, g_focus, synthesising() ? 1 : 0,
                     (lp & 0x40000000) ? 1 : 0, g_chat_open ? "OPEN" : "closed");
        }

        if (!keyboard_is_ours() && !synthesising() && !(lp & 0x40000000)) {
            if (wp == VK_RETURN)
                g_chat_open = !g_chat_open;
            else if (wp == VK_ESCAPE)
                g_chat_open = 0;
        }
        if (!keyboard_is_ours() || synthesising())
            break;
        /* THE OTHER HALF OF THE CAPTURE QUESTION. The page logs every keydown it receives; this
         * logs every one we hand over. A press in the DLL log and not in the page's is the
         * host or CEF dropping it; neither line means focus was never granted, which is a
         * different fix -- focus is taken on a CLICK on a panel-owned pixel, not on hover. */
        if (g_keyfwd_logged < 12) {
            g_keyfwd_logged++;
            log_line("key vk 0x%02X forwarded to the page (focus=%d)", (unsigned int)wp, g_focus);
        }
        push_input(L2CHILL_IN_KEY_DOWN, 0, 0, 0, 0, (unsigned int)wp);
        return 0;

    case WM_KEYUP: case WM_SYSKEYUP:
        /* Swallow the release of a hotkey we swallowed the press of, or the game sees a key
         * that went up without ever having gone down. */
        if (!keyboard_is_ours() && !synthesising() && panel_hotkey((int)wp))
            return 0;

        if (!keyboard_is_ours() || synthesising())
            break;
        push_input(L2CHILL_IN_KEY_UP, 0, 0, 0, 0, (unsigned int)wp);
        return 0;

    case WM_CHAR:
        /* A letter reaching the GAME means text is being entered somewhere in it. Recorded
         * before the panel-focus test below, because that test is about who owns the key and
         * this is about what the player is doing. */
        if (!keyboard_is_ours() && !synthesising() &&
            ((wp >= 'a' && wp <= 'z') || (wp >= 'A' && wp <= 'Z')))
            g_typed_at = GetTickCount();

        if (!keyboard_is_ours() || synthesising())
            break;
        push_input(L2CHILL_IN_CHAR, 0, 0, 0, 0, (unsigned int)wp);
        return 0;

    default:
        break;
    }
    return CallWindowProcA(g_wndproc, hwnd, msg, wp, lp);
}

static void ensure_wndproc(HWND hwnd)
{
    if (g_wndproc || !hwnd)
        return;
    g_hwnd = hwnd;
    g_wndproc = (WNDPROC)SetWindowLongPtrA(hwnd, GWLP_WNDPROC, (LONG_PTR)my_wndproc);
    log_line(g_wndproc ? "WndProc hooked on %p" : "WndProc hook FAILED on %p", hwnd);
}

/* --------------------------------------------------------------- overlay */

struct SCREEN_VERT {
    float x, y, z, rhw;
    DWORD colour;
    float u, v;
};
#define SCREEN_FVF (D3DFVF_XYZRHW | D3DFVF_DIFFUSE | D3DFVF_TEX1)

/* ------------------------------------------------- CEF host + shared frame */

/* This DLL deliberately does NOT start l2chill_cef.exe.
 *
 * L2.exe's manifest requests requireAdministrator, so the client always runs elevated and
 * anything it spawns inherits that. Chromium refuses to run elevated: it relaunches itself
 * de-elevated, and the relaunch then cannot write to a section created by the elevated
 * original. Launching the host from here produced a browser that started and died seconds
 * later, every time.
 *
 * Forcing Chromium to stay elevated (--do-not-de-elevate) would "work" and is the wrong
 * trade -- it puts a browser engine with administrator rights on every player's machine.
 *
 * So the LAUNCHER starts l2chill_cef.exe unelevated, passing the client's pid, and this DLL
 * only maps what it publishes. Reading down an integrity level is always permitted, so an
 * elevated client can read a medium-integrity browser's frames. Verified working in game.
 */
static void ensure_host(void)
{
    if (g_host_started)
        return;
    g_host_started = 1;
    log_line("waiting for l2chill_cef.exe (started by the launcher, not by us)");
}

static void ensure_channel(void)
{
    char name[128];

    if (g_frame)
        return;
    wsprintfA(name, L2CHILL_FRAME_PREFIX "%lu", GetCurrentProcessId());
    g_map = OpenFileMappingA(FILE_MAP_READ | FILE_MAP_WRITE, FALSE, name);
    if (!g_map)
        return;                     /* host not up yet -- retried next frame */

    g_frame = (struct l2chill_frame_header *)
        MapViewOfFile(g_map, FILE_MAP_READ | FILE_MAP_WRITE, 0, 0, 0);
    if (!g_frame) {
        CloseHandle(g_map);
        g_map = NULL;
        return;
    }
    if (g_frame->magic != L2CHILL_FRAME_MAGIC) {
        log_line("shared section has wrong magic 0x%08X", g_frame->magic);
        UnmapViewOfFile(g_frame);
        CloseHandle(g_map);
        g_frame = NULL;
        g_map = NULL;
        return;
    }
    /* The version is the LAYOUT, and until now nobody checked it.
     *
     * This cost an afternoon. A field was removed from the header, both binaries were rebuilt,
     * and only the host was installed -- so the DLL wrote the old layout while the host read
     * the new one, four bytes apart. Everything looked healthy from both sides: the DLL logged
     * that it had captured session keys, the host logged that the page had loaded, and the
     * panel simply never paired because the host was reading a field that no longer sat where
     * it looked. Nothing anywhere said "these two do not agree".
     *
     * Refusing is right rather than harsh: a mismatched layout means every field is suspect,
     * and drawing from it would be worse than not drawing at all. */
    if (g_frame->version != L2CHILL_FRAME_VERSION) {
        log_line("VERSION MISMATCH: host section is v%u, this DLL is v%u -- "
                 "install BOTH dsetup.dll and l2chill_cef.exe from the same build",
                 g_frame->version, (unsigned int)L2CHILL_FRAME_VERSION);
        UnmapViewOfFile(g_frame);
        CloseHandle(g_map);
        g_frame = NULL;
        g_map = NULL;
        return;
    }
    log_line("mapped shared frame %dx%d pitch %d", g_frame->width, g_frame->height,
             g_frame->pitch);

    /* v49: publish where the chat[]/sys[] rings live so the Python farm-brain can read them by
     * offset instead of transcribing the whole clan/party/quest span that precedes them. offsetof
     * is compile-time-correct for exactly the layout we built. Magic written LAST, after a barrier,
     * so a reader that sees the magic is guaranteed to see valid offsets. */
    g_frame->notify_chat_off = (unsigned int)offsetof(struct l2chill_frame_header, chat_seq);
    g_frame->notify_sys_off  = (unsigned int)offsetof(struct l2chill_frame_header, sys_seq);
    MemoryBarrier();
    g_frame->notify_magic = L2CHILL_NOTIFY_MAGIC;
    /* fishing block locator, same pattern (offset first, magic last) */
    g_frame->fish_off = (unsigned int)offsetof(struct l2chill_frame_header, fish_seq);
    MemoryBarrier();
    g_frame->fish_magic = L2CHILL_FISH_MAGIC;
    g_frame->aggro_off = (unsigned int)offsetof(struct l2chill_frame_header, aggro_seq);
    MemoryBarrier();
    g_frame->aggro_magic = L2CHILL_AGGRO_MAGIC;
    g_frame->hk_off = (unsigned int)offsetof(struct l2chill_frame_header, hk_watch);
    MemoryBarrier();
    g_frame->hk_magic = L2CHILL_HOTKEY_MAGIC;
    g_frame->party_off = (unsigned int)offsetof(struct l2chill_frame_header, party_seq);
    g_frame->ask_off = (unsigned int)offsetof(struct l2chill_frame_header, ask_seq);
    MemoryBarrier();
    g_frame->party_magic = L2CHILL_PARTY_MAGIC;

    /* A section mapped AFTER the character entered the world (the bot started later, or the
     * client was relaunched under a new pid with no bot running): everything this DLL already
     * knows goes in now, or the frame stays empty until the server happens to resend it --
     * the name / level / max HP come with UserInfo at world entry only, and a character idle
     * at full HP gets no StatusUpdate either. The bot saw "no character" on such a client all
     * afternoon (2026-09-20). The lists the DLL does not cache (skills, the bag) are asked
     * for again; buffs arrive with the next change. */
    /* ...but NOT from here: this is the render thread, and the network thread writes the same
     * blocks -- two writers per seqlock can leave a seq odd for good. The network thread does it
     * on its next inbound packet (republish_if_pending). */
    g_republish_pending = 1;
}

/* Called by the network thread (feed_inbound), the only writer of the published blocks. */
static void republish_if_pending(void)
{
    if (!g_republish_pending || !g_frame || !g_vitals.have)
        return;
    g_republish_pending = 0;
    publish_vitals("mapped");
    publish_target();
    publish_radar();
    publish_pet();
    publish_party();
    bridge_lock();
    if (can_inject()) {
        if (g_inject_len == 0 && simple_packet(0x3F, -1, 0))   /* RequestSkillList -> SkillList */
            bridge_kick();
        g_refresh_bag_at = GetTickCount() + 1500;   /* RequestItemList a moment later (one packet in flight at a time) */
    }
    bridge_unlock();
    log_line("republished the cached state into the new section");
}

/* ---- hotkeys for the assist mode ----------------------------------------------------------
 * Polled from Present (once per frame, ~60 Hz): a watched key going from up to down while the
 * game window is the foreground window is one press. Nothing is hooked, nothing is swallowed --
 * the game still sees the key, so pick keys the game does not use (F9-F12 are free by default). */
static unsigned char g_hk_down[L2CHILL_HOTKEY_MAX];

static void poll_hotkeys(void)
{
    unsigned int i;
    int front;

    if (!g_frame)
        return;
    front = (g_hwnd != NULL && GetForegroundWindow() == g_hwnd);
    for (i = 0; i < L2CHILL_HOTKEY_MAX; i++) {
        unsigned int vk = g_frame->hk_watch[i];
        int down;
        if (!vk || vk > 254) { g_hk_down[i] = 0; continue; }
        down = front && (GetAsyncKeyState((int)vk) & 0x8000) != 0;
        if (down && !g_hk_down[i]) {
            unsigned int mods = 0;
            if (GetAsyncKeyState(VK_SHIFT) & 0x8000)   mods |= 1;
            if (GetAsyncKeyState(VK_CONTROL) & 0x8000) mods |= 2;
            if (GetAsyncKeyState(VK_MENU) & 0x8000)    mods |= 4;
            g_frame->hk_last = vk;
            g_frame->hk_mods = mods;
            MemoryBarrier();
            g_frame->hk_seq++;
            log_line("hotkey: vk %u pressed (mods %u)", vk, mods);
        }
        g_hk_down[i] = (unsigned char)down;
    }
}

/* Copy the newest browser frame into our texture. D3DPOOL_MANAGED so it survives a device
 * reset without us having to recreate it -- device-loss handling is a milestone of its own. */
static void upload_frame(IDirect3DDevice9 *dev)
{
    D3DLOCKED_RECT lr;
    RECT sub;
    unsigned int s1, s2, id;
    const unsigned char *src;
    unsigned char *dst;
    int y, w, h, pitch;
    int dx, dy, dw, dh, whole;

    if (!g_frame)
        return;
    /* GEOMETRY IS READ INSIDE THE SEQLOCK NOW, not ahead of it.
     *
     * width, height and pitch used to be written once in Open() and never again, so reading them
     * before sampling seq was safe. Adding the resize made them mutable from the host's UI
     * thread, and this became a torn read: pick up a NEW width beside an OLD pitch, sample seq
     * afterwards so both samples match, and the tear is accepted as coherent -- a frame copied
     * at the wrong stride, and g_texture_w recorded wrong on top. */
    s1 = g_frame->seq;
    if (s1 == g_last_seq || (s1 & 1))
        return;                     /* nothing new, or the writer is mid-frame */

    w = g_frame->width;
    h = g_frame->height;
    pitch = g_frame->pitch;
    if (w <= 0 || h <= 0 || w > L2CHILL_FRAME_MAX_W || h > L2CHILL_FRAME_MAX_H)
        return;

    /* Read WITH the geometry, under the same seqlock sample, for the same reason: a dirty rect
     * taken from one frame and pixels from the next is a region uploaded from the wrong image. */
    id = g_frame->frame_id;
    dx = (int)g_frame->dirty_x;
    dy = (int)g_frame->dirty_y;
    dw = (int)g_frame->dirty_w;
    dh = (int)g_frame->dirty_h;

    /* Rebuild if the device now presenting is not the one this texture belongs to.
     *
     * A D3D9 texture is owned by its device. If the client makes a second device -- which is
     * a normal thing to do on a mode change -- every draw with the old texture silently does
     * nothing, and the overlay "vanishes" with a completely clean log. */
    if (g_texture && (dev != g_texture_dev)) {
        log_line("presenting device changed; rebuilding the texture");
        IDirect3DTexture9_Release(g_texture);
        g_texture = NULL;
        g_last_seq = 0;
        g_tex_primed = 0;
    }

    /* AND REBUILD IT WHEN THE SURFACE IS RESIZED. THIS IS THE ALT+ENTER CRASH.
     *
     * w, h and pitch are re-read from the shared frame on every call, but the texture was only
     * ever rebuilt when the DEVICE POINTER changed. Alt+Enter does not change it: D3D9 handles
     * the mode switch internally, so the same device comes back at a new size -- which is also
     * why Reset was never seen and why hooking it never helped.
     *
     * The host resizes the browser surface to match, so the next frame arrives with new w/h and
     * the copy below then writes `h` rows of `w * 4` bytes into a texture still allocated for
     * the OLD dimensions. Past the end of the locked region, every frame, until something
     * notices. That is the heap corruption: silent when written, fatal much later, and killed
     * the process through a fail-fast no exception handler ever saw.
     *
     * It explains the asymmetry exactly. This client is fullscreen at 1280x800 and windowed at
     * 1332x833 -- BIGGER. Going to windowed grows the surface past the texture and overruns it;
     * going back shrinks it and merely wastes space, which is why only one direction crashed.
     */
    if (g_texture && (w != g_texture_w || h != g_texture_h)) {
        log_line("surface resized %dx%d -> %dx%d; rebuilding the texture",
                 g_texture_w, g_texture_h, w, h);
        IDirect3DTexture9_Release(g_texture);
        g_texture = NULL;
        g_last_seq = 0;
        g_tex_primed = 0;
    }

    if (!g_texture) {
        if (FAILED(IDirect3DDevice9_CreateTexture(dev, w, h, 1, 0, D3DFMT_A8R8G8B8,
                                                  D3DPOOL_MANAGED, &g_texture, NULL))) {
            /* DO NOT DROP g_frame HERE. It used to, to "stop retrying every frame" -- but
             * g_frame is the shared channel the vitals, the inventory, the bind table and the
             * bridge all read. Throwing it away over one failed allocation killed the entire
             * panel permanently, and the commonest reason this call fails is a device that is
             * merely LOST, which is temporary. Log once and let the next frame try again; the
             * device check above means "every frame" is no longer the busy loop it was. */
            if (!g_tex_fail_logged) {
                g_tex_fail_logged = 1;
                log_line("CreateTexture %dx%d FAILED; retrying on later frames", w, h);
            }
            return;
        }
        g_tex_fail_logged = 0;
        g_texture_dev = dev;
        g_texture_w = w;
        g_texture_h = h;
        g_tex_primed = 0;           /* a fresh texture holds nothing; the first copy must be full */
        log_line("created %dx%d texture for the browser surface", w, h);
    }

    /* CAN THIS FRAME BE APPLIED AS A PATCH?
     *
     * Only if the texture already holds the frame immediately before it. Every other case --
     * a texture just created, a frame we never saw because the render thread was busy, a rect
     * that does not fit what we allocated -- means the region outside the rect is unknown, and
     * patching would leave whatever stale pixels the texture happened to contain. Falling back
     * to the whole surface is always correct because the shared section always holds all of it;
     * only the COPY was ever partial. */
    whole = !g_tex_primed || id != g_last_frame_id + 1u;
    if (dw <= 0 || dh <= 0 || dx < 0 || dy < 0 ||
        dx + dw > g_texture_w || dy + dh > g_texture_h ||
        dx + dw > w || dy + dh > h)
        whole = 1;
    if (whole) {
        /* CLAMPED TO WHAT WAS ALLOCATED, not to what the shared frame currently claims.
         *
         * The rebuild above should make these equal every time. This is here because the cost
         * of them ever disagreeing again is not a wrong-looking overlay, it is writing past a
         * locked region and corrupting the heap -- and that failure is invisible until it kills
         * the process somewhere else entirely. A bound that cannot be wrong is worth two
         * comparisons per frame. */
        dx = 0;
        dy = 0;
        dw = (w < g_texture_w) ? w : g_texture_w;
        dh = (h < g_texture_h) ? h : g_texture_h;
        if (dw <= 0 || dh <= 0)
            return;
    }

    /* Lock only the region being written. On a MANAGED texture the locked rectangle is also
     * what gets marked dirty, so this bounds the driver's upload to the GPU as well as our
     * own copy -- which is the half of the cost we cannot see from here. */
    sub.left = dx;
    sub.top = dy;
    sub.right = dx + dw;
    sub.bottom = dy + dh;
    if (FAILED(IDirect3DTexture9_LockRect(g_texture, 0, &lr, &sub, 0)))
        return;
    src = L2CHILL_FRAME_PIXELS(g_frame);
    dst = (unsigned char *)lr.pBits;   /* points at the sub-rect's own top-left, not the surface's */
    {
        size_t bytes = (size_t)dw * 4;
        if (bytes > (size_t)lr.Pitch)
            bytes = (size_t)lr.Pitch;
        for (y = 0; y < dh; y++)
            memcpy(dst + (size_t)y * lr.Pitch,
                   src + (size_t)(dy + y) * pitch + (size_t)dx * 4, bytes);
    }
    IDirect3DTexture9_UnlockRect(g_texture, 0);

    /* Seqlock check: if the writer moved while we copied, drop this frame and retry next
     * time rather than showing a torn one. */
    s2 = g_frame->seq;
    if (s1 != s2)
        return;
    g_last_seq = s1;
    /* Only now is the texture known to hold frame `id` in full. Recording it before the check
     * would let a TORN patch count as applied, and the next frame would be stitched onto it --
     * a permanently wrong rectangle that no later paint touches. */
    g_last_frame_id = id;
    g_tex_primed = 1;
    /* Counted here, where a frame is actually kept. It was declared and reported but never
     * incremented, so every heartbeat said "0 uploads" while the panel was plainly on screen
     * -- a diagnostic that quietly contradicted the evidence. */
    ++g_upload_count;
    if (!g_logged_frame) {
        g_logged_frame = 1;
        log_line("first browser frame uploaded (seq %u)", s1);
    }

    /* Report whether the page is painting ANYTHING.
     *
     * A fully transparent frame and a broken draw look identical from the outside: the panel
     * is not on screen. They have completely different causes -- the page hid its own window
     * versus the client refusing our geometry -- so it is worth one cheap sample to tell them
     * apart. Every 64th pixel on every 8th row is plenty to notice a 340px window.
     *
     * NOT EVERY FRAME any more. Those samples are scattered across the whole 8 MB section, so
     * each one is its own cache miss -- roughly 4,000 of them at 1920x1080. That was affordable
     * beside a full-surface copy and is not beside a 300x60 patch: the diagnostic would have
     * become the most expensive thing left in this function. It only reports TRANSITIONS, and a
     * transition that is noticed a second and a half late is still noticed. */
    if ((g_upload_count & 15u) == 0u) {
        int any = 0, yy, xx;
        for (yy = 0; yy < h && !any; yy += 8) {
            const unsigned char *row = src + (size_t)yy * pitch;
            for (xx = 0; xx < w; xx += 64) {
                if (row[(size_t)xx * 4 + 3] >= PANEL_ALPHA_MIN) { any = 1; break; }
            }
        }
        note_page_state(any ? NULL : "the page is painting nothing (window hidden?)");
    }
}

/* Report a CHANGE in whether the overlay is drawing, and why it stopped.
 *
 * The panel once vanished mid-session with a completely clean log: still injected, still
 * hooked, still receiving frames, just never drawing. Logging every frame would be useless
 * noise, so this logs only transitions -- which is exactly the moment worth knowing about. */
static const char *g_draw_state;

/* Same transition-only logging, for whether the PAGE is drawing anything, as opposed to
 * whether WE are. Two different failures that look identical on screen. */
static const char *g_page_state;

static void note_page_state(const char *reason)
{
    if (reason == g_page_state)
        return;
    g_page_state = reason;
    log_line(reason ? "page content: %s" : "page content: visible", reason ? reason : "");
}

static void note_draw_state(const char *reason)
{
    /* Compare pointers, not strings: every caller passes a literal, so identity is enough
     * and this runs on the render thread once per frame. */
    if (reason == g_draw_state)
        return;
    g_draw_state = reason;
    log_line(reason ? "overlay NOT drawing: %s" : "overlay drawing", reason ? reason : "");
}

/* Draw the browser surface into the client's frame. Falls back to a flat placeholder while
 * the CEF host is still starting, so "no panel" is visibly different from "no hook". */
static void draw_panel(IDirect3DDevice9 *dev)
{
    D3DVIEWPORT9 vp;
    struct SCREEN_VERT quad[4];
    IDirect3DStateBlock9 *saved = NULL;
    IDirect3DSurface9 *saved_rt = NULL, *saved_ds = NULL;
    float left = (float)PANEL_X, top = (float)PANEL_Y, right, bottom;
    DWORD tint = D3DCOLOR_ARGB(255, 255, 255, 255);

    /* Nothing to draw until the browser has published a frame. Previously a placeholder
     * quad stood in, which is wrong now the surface is transparent and viewport-sized: it
     * would tint the entire screen while the browser started. */
    if (!g_texture || g_last_seq == 0 || !g_frame) {
        note_draw_state("waiting for a browser frame");
        return;
    }
    if (FAILED(IDirect3DDevice9_GetViewport(dev, &vp))) {
        note_draw_state("GetViewport failed");
        return;
    }
    right = left + (float)g_frame->width;
    bottom = top + (float)g_frame->height;

    /* Save and restore device state around our draw. The client sets most state per-frame,
     * but "most" is not "all" -- leaking state here would corrupt its rendering in ways that
     * look nothing like an overlay bug. */
    if (FAILED(IDirect3DDevice9_CreateStateBlock(dev, D3DSBT_ALL, &saved)))
        saved = NULL;

    /* THE HALF-PIXEL OFFSET, and it is why the text looked soft.
     *
     * With pre-transformed vertices (D3DFVF_XYZRHW) Direct3D 9 samples a texture at PIXEL
     * CENTRES, but a vertex at x = 0 sits on the pixel's left EDGE. Drawn without correction,
     * every screen pixel lands exactly halfway between two texels, and the linear filter dutifully
     * returns the average of both. The result is a perfect one-to-one copy that is nonetheless
     * blurred everywhere -- unnoticeable on a gradient, and ruinous on 11px type, which is most
     * of this panel.
     *
     * Subtracting half a pixel from the position puts texel centres under pixel centres, so the
     * filter returns each texel exactly. This is the oldest gotcha in the API and it does not
     * announce itself: nothing fails, the overlay simply never looks sharp.
     *
     * The texture coordinates are NOT adjusted. The correction belongs on the geometry; moving
     * it into u/v shifts the image by half a texel instead of aligning it. */
    quad[0].x = left  - 0.5f; quad[0].y = top    - 0.5f; quad[0].u = 0.0f; quad[0].v = 0.0f;
    quad[1].x = right - 0.5f; quad[1].y = top    - 0.5f; quad[1].u = 1.0f; quad[1].v = 0.0f;
    quad[2].x = left  - 0.5f; quad[2].y = bottom - 0.5f; quad[2].u = 0.0f; quad[2].v = 1.0f;
    quad[3].x = right - 0.5f; quad[3].y = bottom - 0.5f; quad[3].u = 1.0f; quad[3].v = 1.0f;
    for (int i = 0; i < 4; i++) {
        quad[i].z = 0.0f;
        quad[i].rhw = 1.0f;
        quad[i].colour = tint;
    }

    /* Point at the BACK BUFFER, explicitly.
     *
     * This is the likely reason the overlay vanished once the world loaded while every log
     * line said it was drawing: the client renders through its own render target, and our
     * quad was going there instead of to the screen. At the login screen there is barely any
     * state set, which is exactly why it looked fine there. */
    {
        IDirect3DSurface9 *back = NULL;

        /* A D3D9 state block does NOT capture the render target or the depth-stencil
         * surface. Changing them and relying on Apply() to put them back leaves the engine
         * with no depth surface, and UE2 asserts on the next frame:
         *     Assertion failed: !FAILED(GetDepthStencilSurface(...)) [D3DRenderInterface.cpp]
         * So these two are saved and restored by hand, below. */
        IDirect3DDevice9_GetRenderTarget(dev, 0, &saved_rt);
        /* Fails when nothing is bound, which is legal; saved_ds stays NULL and restoring
         * NULL is exactly right. */
        if (FAILED(IDirect3DDevice9_GetDepthStencilSurface(dev, &saved_ds)))
            saved_ds = NULL;

        if (SUCCEEDED(IDirect3DDevice9_GetBackBuffer(dev, 0, 0, D3DBACKBUFFER_TYPE_MONO, &back))) {
            IDirect3DDevice9_SetRenderTarget(dev, 0, back);
            IDirect3DSurface9_Release(back);
        }
        /* Nothing about a 2D overlay should be depth tested, and a depth surface of the
         * wrong size fails the draw outright. */
        IDirect3DDevice9_SetDepthStencilSurface(dev, NULL);
        IDirect3DDevice9_SetViewport(dev, &vp);
    }

    IDirect3DDevice9_SetTexture(dev, 0, (IDirect3DBaseTexture9 *)g_texture);
    IDirect3DDevice9_SetPixelShader(dev, NULL);
    IDirect3DDevice9_SetVertexShader(dev, NULL);
    IDirect3DDevice9_SetVertexDeclaration(dev, NULL);

    /* Every one of these can silently swallow the draw if the client left it set. Assume
     * nothing: an overlay has to state its entire pipeline, not just the interesting parts. */
    IDirect3DDevice9_SetRenderState(dev, D3DRS_ZENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_ZWRITEENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_STENCILENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_SCISSORTESTENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_ALPHATESTENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_FOGENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_CLIPPING, TRUE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_CLIPPLANEENABLE, 0);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_SRGBWRITEENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_COLORWRITEENABLE,
                                    D3DCOLORWRITEENABLE_RED | D3DCOLORWRITEENABLE_GREEN |
                                    D3DCOLORWRITEENABLE_BLUE | D3DCOLORWRITEENABLE_ALPHA);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_LIGHTING, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_CULLMODE, D3DCULL_NONE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_FILLMODE, D3DFILL_SOLID);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_ALPHABLENDENABLE, TRUE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_BLENDOP, D3DBLENDOP_ADD);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_SEPARATEALPHABLENDENABLE, FALSE);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_SRCBLEND, D3DBLEND_SRCALPHA);
    IDirect3DDevice9_SetRenderState(dev, D3DRS_DESTBLEND, D3DBLEND_INVSRCALPHA);
    /* Anything the client left configured on stage 1+ would combine with ours. */
    IDirect3DDevice9_SetTextureStageState(dev, 1, D3DTSS_COLOROP, D3DTOP_DISABLE);
    IDirect3DDevice9_SetTextureStageState(dev, 1, D3DTSS_ALPHAOP, D3DTOP_DISABLE);
    /* The client leaves its own texture stages configured; state ours explicitly or the
     * page picks up whatever colour op the last world draw happened to leave behind. */
    IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_COLOROP, D3DTOP_MODULATE);
    IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_COLORARG1, D3DTA_TEXTURE);
    IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_COLORARG2, D3DTA_DIFFUSE);
    IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_ALPHAOP, D3DTOP_MODULATE);
    IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_ALPHAARG1, D3DTA_TEXTURE);
    IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_ALPHAARG2, D3DTA_DIFFUSE);
    /* POINT, now that the geometry is aligned. The browser surface is the size of the viewport
     * and is drawn one-to-one, so there is nothing to interpolate between -- a linear filter can
     * only ever soften, never improve. With the half-pixel correction above the two agree
     * anyway; point sampling makes that guarantee rather than relying on it. */
    IDirect3DDevice9_SetSamplerState(dev, 0, D3DSAMP_MINFILTER, D3DTEXF_POINT);
    IDirect3DDevice9_SetSamplerState(dev, 0, D3DSAMP_MAGFILTER, D3DTEXF_POINT);
    IDirect3DDevice9_SetSamplerState(dev, 0, D3DSAMP_ADDRESSU, D3DTADDRESS_CLAMP);
    IDirect3DDevice9_SetSamplerState(dev, 0, D3DSAMP_ADDRESSV, D3DTADDRESS_CLAMP);
    IDirect3DDevice9_SetFVF(dev, SCREEN_FVF);
    IDirect3DDevice9_DrawPrimitiveUP(dev, D3DPT_TRIANGLESTRIP, 2, quad,
                                     sizeof(struct SCREEN_VERT));

#ifdef L2CHILL_DRAW_MARKER
    /* Diagnostic: a solid square that depends on NOTHING but the draw call itself -- no
     * browser texture, no shared memory, no page content.
     *
     * The panel has vanished on entering the world three times now while every log line said
     * it was still drawing, and each fix was a guess. This splits the question in one test:
     *   marker visible, panel not  -> the texture or the page is the problem
     *   marker gone too            -> our draw is not reaching the screen at all
     * Remove once the cause is known. */
    {
        struct SCREEN_VERT m[4];
        float mx = (float)vp.Width - 70.0f, my = 10.0f;
        int i;
        m[0].x = mx;        m[0].y = my;
        m[1].x = mx + 60.0f; m[1].y = my;
        m[2].x = mx;        m[2].y = my + 60.0f;
        m[3].x = mx + 60.0f; m[3].y = my + 60.0f;
        for (i = 0; i < 4; i++) {
            m[i].z = 0.0f;
            m[i].rhw = 1.0f;
            m[i].colour = D3DCOLOR_ARGB(255, 255, 0, 255);   /* magenta: never a game colour */
            m[i].u = 0.0f;
            m[i].v = 0.0f;
        }
        IDirect3DDevice9_SetTexture(dev, 0, NULL);
        IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_COLORARG1, D3DTA_DIFFUSE);
        IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_COLOROP, D3DTOP_SELECTARG1);
        IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_ALPHAARG1, D3DTA_DIFFUSE);
        IDirect3DDevice9_SetTextureStageState(dev, 0, D3DTSS_ALPHAOP, D3DTOP_SELECTARG1);
        IDirect3DDevice9_DrawPrimitiveUP(dev, D3DPT_TRIANGLESTRIP, 2, m,
                                         sizeof(struct SCREEN_VERT));
    }
#endif

    /* Put back what the state block cannot: the render target and depth-stencil surface.
     * Order matters -- restore these before Apply(), so the state block's viewport lands on
     * the surfaces the client expects. */
    if (saved_rt) {
        IDirect3DDevice9_SetRenderTarget(dev, 0, saved_rt);
        IDirect3DSurface9_Release(saved_rt);
    }
    IDirect3DDevice9_SetDepthStencilSurface(dev, saved_ds);   /* NULL is valid and correct */
    if (saved_ds)
        IDirect3DSurface9_Release(saved_ds);

    if (saved) {
        IDirect3DStateBlock9_Apply(saved);
        IDirect3DStateBlock9_Release(saved);
    }

    note_draw_state(NULL);          /* NULL == drawing normally */

    if (!g_logged_draw) {
        g_logged_draw = 1;
        log_line("first draw, viewport %lux%lu, state block %s",
                 vp.Width, vp.Height, saved ? "in use" : "UNAVAILABLE");
    }

    /* Which surface are we actually painting?
     *
     * The marker quad -- which depends on no texture, no shared memory and no page content --
     * also vanishes once the world loads, while every log line says we are drawing. That
     * means the draw is landing somewhere that is never displayed. The likeliest cause in a
     * UE2 client is an ADDITIONAL SWAP CHAIN for the game viewport: the device's Present
     * shows swap chain 0, but the visible frame belongs to another one.
     *
     * Report the swap chain count and whether the render target we were handed is swap chain
     * 0's back buffer, on change only. */
    {
        UINT chains = IDirect3DDevice9_GetNumberOfSwapChains(dev);
        IDirect3DSurface9 *bb0 = NULL;
        int same = -1;
        if (SUCCEEDED(IDirect3DDevice9_GetBackBuffer(dev, 0, 0, D3DBACKBUFFER_TYPE_MONO, &bb0))) {
            same = (saved_rt == bb0) ? 1 : 0;
            IDirect3DSurface9_Release(bb0);
        }
        if ((chains != g_logged_chains) || (same != g_logged_same_rt)) {
            g_logged_chains = chains;
            g_logged_same_rt = same;
            log_line("present: %u swap chain(s); incoming render target %s swap chain 0",
                     chains, same == 1 ? "IS" : (same == 0 ? "is NOT" : "unknown vs"));
        }
    }
}

/* TELL THE HOST HOW BIG THE CLIENT ACTUALLY IS.
 *
 * The browser surface was whatever the launcher passed at startup and nothing ever changed it,
 * which was invisible while the client only ran at one resolution. On this machine windowed
 * (1332x833) is LARGER than fullscreen (1280x800), so after Alt+Enter the panel covered the
 * top-left of the window and the strip past it had no panel in it at all -- nothing could be
 * dragged there and every click fell through. It read as the HUD being blocked.
 *
 * The back buffer is the right thing to measure: it is the surface we draw onto, so matching it
 * is what makes the panel cover exactly the client area. The viewport is not -- the client
 * changes it per draw call.
 *
 * Only a REQUEST. The host owns the browser and does the resize on its own UI thread; we simply
 * publish the number and let it act. Writing it every frame is fine and idempotent -- the host
 * compares before doing anything -- so there is no state here to get out of step.
 */
static void request_surface_size(IDirect3DDevice9 *dev)
{
    IDirect3DSurface9 *back = NULL;
    D3DSURFACE_DESC d;

    if (!g_frame)
        return;
    if (FAILED(IDirect3DDevice9_GetBackBuffer(dev, 0, 0, D3DBACKBUFFER_TYPE_MONO, &back)) || !back)
        return;
    if (SUCCEEDED(IDirect3DSurface9_GetDesc(back, &d)) &&
        d.Width > 0 && d.Height > 0 &&
        d.Width <= L2CHILL_FRAME_MAX_W && d.Height <= L2CHILL_FRAME_MAX_H) {
        if (g_frame->want_w != d.Width || g_frame->want_h != d.Height) {
            g_frame->want_w = d.Width;
            g_frame->want_h = d.Height;
            log_line("client surface is %ux%u; asked the host to match it", d.Width, d.Height);
        }
    }
    IDirect3DSurface9_Release(back);
}

/* Everything a frame needs, on whichever device is presenting it. Both present hooks below
 * call this; nothing here assumes which one it came from. */
/* DECLARED, not left implicit. This is called ~400 lines before it is defined, and C's implicit
 * declaration rule made that compile: the compiler assumed `extern int mode_change_in_flight()`,
 * which happened to match a `static int ...(void)` closely enough to link. It has been warning
 * C4013 on every build.
 *
 * Worth fixing rather than filtering out, because of WHERE it is: the next few lines are the
 * mode-change stand-down that took six wrong fixes to find, and an implicit int is how a
 * mismatched return silently becomes garbage. */
static int mode_change_in_flight(void);

static void overlay_frame(IDirect3DDevice9 *dev)
{
    HRESULT began, coop;

    ensure_host();
    ensure_channel();

#ifdef MYTHIC_NO_CRYPT
    /* NO in-game overlay on MythicLand. The bot uses the external panel, so every per-frame D3D
     * operation below -- texture upload, state blocks, draws, device-lost/mode-change handling --
     * is dead weight AND is exactly the code the notes below blame for crashing the client during
     * device-state changes. On this VM's virtual GPU that is our prime suspect for the passive
     * ~10-15 min crashes. ensure_channel() above already mapped the shared frame, so state
     * reading and publishing are unaffected -- we just never touch the GPU ourselves. */
    return;
#endif

    if (g_off_draw)
        return;                 /* the A/B switch; see read_overlay_switch */

    /* AND NOT WHILE THE DISPLAY MODE IS CHANGING.
     *
     * Standing the watcher down was not enough: with it silenced through the switch and only
     * the drawing left running, fullscreen -> windowed still went. l2chill.off disables BOTH,
     * and with it the client survives -- so the drawing is the half that had not been ruled out
     * and this is what rules it out.
     *
     * We upload a texture and issue draws from inside the client's own Present, and through a
     * mode switch the runtime is replacing the device and the swap chain underneath that call.
     * Three seconds of no overlay costs a few frames of a HUD that redraws continuously.
     */
    if (mode_change_in_flight()) {
        /* AND LET GO OF THE TEXTURE WHILE IT HAPPENS.
         *
         * Standing down was not enough, and the switch experiment says why. With drawing
         * disabled, upload_frame never runs and NO TEXTURE IS EVER CREATED -- and that is the
         * configuration that survives Alt+Enter. Not drawing is incidental; holding a
         * device-owned resource across the mode switch is what differs.
         *
         * We never see it coming any other way: D3D9 handles Alt+Enter internally, so no Reset
         * arrives on the vtable we hooked and no new device is created. The window message is
         * the only warning there is, and this is what to do with it.
         *
         * g_last_seq is cleared so the next good frame re-uploads rather than being skipped as
         * one we have already seen.
         */
        if (g_texture) {
            IDirect3DTexture9_Release(g_texture);
            g_texture = NULL;
            g_texture_dev = NULL;
            g_texture_w = g_texture_h = 0;
            g_last_seq = 0;
            log_line("mode change: released the texture and stood the overlay down");
        }
        return;
    }

    /* NOTHING MAY TOUCH A LOST DEVICE, and this is where alt-tab was crashing the client.
     *
     * Alt-tab out of fullscreen, a resolution change or a switch to windowed mode all put the
     * device into D3DERR_DEVICELOST. The client handles that: it releases its own resources and
     * calls Reset. We were drawing straight through it -- creating a state block, locking a
     * texture and issuing draws against a device that cannot serve any of them -- every frame,
     * from the client's own present. The log said the crash was BEFORE the reset: my_Reset was
     * hooked and never once ran.
     *
     * D3DERR_DEVICENOTRESET means the loss is over and the client has not reset yet; that is
     * its call to make, not ours, so we do nothing until it does. The texture goes now either
     * way: it is recreated on the first good frame, and holding one across a mode change is how
     * the panel used to come back blank.
     */
    coop = IDirect3DDevice9_TestCooperativeLevel(dev);
    if (FAILED(coop)) {
        if (g_texture) {
            IDirect3DTexture9_Release(g_texture);
            g_texture = NULL;
            g_texture_dev = NULL;
            g_last_seq = 0;             /* re-upload once the device is usable again */
            log_line("device not usable (0x%08X); overlay stood down until it is", coop);
        }
        return;
    }

    request_surface_size(dev);
    upload_frame(dev);

    /* Draw whether or not BeginScene succeeds.
     *
     * It fails if the device is already inside a scene, which some engines manage to be at
     * Present time. Skipping the draw in that case is how the panel silently stopped
     * appearing after the world loaded -- it was still hooked, still uploading frames, and
     * simply never drawing. If we did not open the scene we must not close it either. */
    began = IDirect3DDevice9_BeginScene(dev);
    draw_panel(dev);
    if (SUCCEEDED(began))
        IDirect3DDevice9_EndScene(dev);
}

static void start_module_watcher(void);   /* defined with the IAT hooks, below */

/* The OTHER way a D3D9 frame can reach the screen.
 *
 * IDirect3DDevice9::Present and IDirect3DSwapChain9::Present are separate entry points on
 * separate vtables. A client that switches from one to the other -- and UE2 has both paths --
 * disappears from a hook on the first with no error, no reset and nothing in the log. That is
 * exactly the shape of this bug: the present heartbeat below stopped dead the moment the world
 * loaded, while the client carried on rendering.
 *
 * Hooking this costs nothing if it is never called, and answers the question if it is. */
static HRESULT STDMETHODCALLTYPE my_sc_present(IDirect3DSwapChain9 *sc, const RECT *src,
                                               const RECT *dst, HWND wnd, const RGNDATA *dirty,
                                               DWORD flags)
{
    /* Has the device path produced a frame since we were last here? If it has, it is still
     * driving the frame and drawing again here would blend the panel into the same frame
     * twice. If it has not, this is now the only path there is, and drawing is our job. */
    const int device_path_alive = (g_present_count != g_present_at_last_sc);
    IDirect3DDevice9 *dev = NULL;

    g_present_at_last_sc = g_present_count;

    if ((++g_sc_present_count % 600u) == 0u) {
        log_line("swapchain present heartbeat: %u frames (device path %s)",
                 g_sc_present_count, device_path_alive ? "alive" : "SILENT");
    }

    if (!device_path_alive) {
        if (SUCCEEDED(IDirect3DSwapChain9_GetDevice(sc, &dev)) && dev) {
            overlay_frame(dev);
            IDirect3DDevice9_Release(dev);
        }
    }

    return real_sc_present(sc, src, dst, wnd, dirty, flags);
}

/* Counting only, drawing nothing. This is the fork in the road, and it is worth one hook:
 *
 *   EndScene rising, Present flat  -> the world IS drawn with this D3D9 device, and leaves by
 *                                     a path that is not on either vtable we patched
 *   both flat                      -> the world is not drawn with this device at all, and the
 *                                     answer is a different renderer or a second d3d9 image
 *
 * The overlay used to draw from here and was painted over by the client's own UI, which is why
 * it moved to Present. Nothing is drawn here now -- this only counts. */
static HRESULT STDMETHODCALLTYPE my_EndScene(IDirect3DDevice9 *dev)
{
    ++g_endscene_count;
    return real_EndScene(dev);
}

/* Reach the swap chain vtable through the one object we are guaranteed to have. The vtable is
 * shared by every swap chain in the process, so this covers chains we never see created. */
static void hook_swapchain_present(IDirect3DDevice9 *dev)
{
    IDirect3DSwapChain9 *sc = NULL;

    if (FAILED(IDirect3DDevice9_GetSwapChain(dev, 0, &sc)) || !sc)
        return;
    g_sc_present_slot = vtable_slot(sc, VT_SWAPCHAIN_PRESENT);
    if (hook_vtable_once(sc, VT_SWAPCHAIN_PRESENT, my_sc_present, (void **)&real_sc_present))
        log_line("swapchain Present hooked");
    IDirect3DSwapChain9_Release(sc);
}

/* Draw from Present, not EndScene.
 *
 * EndScene worked at the login screen and vanished the moment the world loaded: in game the
 * client renders the scene, calls EndScene, and then draws its own UI, so our quad was being
 * painted over every frame. Present is the last call of the frame, which is where an overlay
 * belongs -- but a draw needs to be inside a scene, so we open and close one ourselves. */
static HRESULT STDMETHODCALLTYPE my_Present(IDirect3DDevice9 *dev, const RECT *src,
                                            const RECT *dst, HWND wnd, const RGNDATA *dirty)
{
    /* Heartbeat, because transition-only logging cannot tell these two apart:
     *     "Present is still being called and we are drawing"
     *     "Present stopped being called, so nothing logs anything ever again"
     * Both look like silence.
     *
     * Answered on 2026-08-01: it STOPS. Zero heartbeats across three and a half minutes of
     * in-world play, having logged the first draw at the login screen. The client is not
     * calling this function at all once the world loads. */
    if ((++g_present_count % 600u) == 0u) {
        log_line("present heartbeat: %u frames, %u uploads", g_present_count, g_upload_count);
    }

    /* Cheap and idempotent, and this is the only thread we are certain runs early enough. */
    start_module_watcher();
    run_panel_commands();
    poll_hotkeys();
    if (!real_sc_present)
        hook_swapchain_present(dev);

    overlay_frame(dev);

    return real_Present(dev, src, dst, wnd, dirty);
}

/* A device reset (alt-tab, resolution or mode change, entering the world) invalidates
 * device-bound state. The texture is D3DPOOL_MANAGED so it survives, but recreating it is
 * cheap and removes a whole class of "the panel came back blank" problems. */
static HRESULT STDMETHODCALLTYPE my_Reset(IDirect3DDevice9 *dev, D3DPRESENT_PARAMETERS *pp)
{
    HRESULT hr;

    if (g_texture) {
        IDirect3DTexture9_Release(g_texture);
        g_texture = NULL;
        g_last_seq = 0;          /* force the next frame to re-upload */
    }
    hr = real_Reset(dev, pp);
    log_line("device reset (%s, %lux%lu) -> 0x%08X",
             (pp && pp->Windowed) ? "windowed" : "fullscreen",
             pp ? pp->BackBufferWidth : 0, pp ? pp->BackBufferHeight : 0, hr);
    return hr;
}

static HRESULT STDMETHODCALLTYPE my_CreateDevice(IDirect3D9 *self, UINT adapter,
                                                 D3DDEVTYPE type, HWND focus, DWORD flags,
                                                 D3DPRESENT_PARAMETERS *pp,
                                                 IDirect3DDevice9 **out)
{
    HRESULT hr = real_CreateDevice(self, adapter, type, focus, flags, pp, out);

    if (FAILED(hr) || !out || !*out)
        return hr;

    /* LET GO OF THE OLD DEVICE'S TEXTURE, HERE, BEFORE ANYTHING ELSE.
     *
     * THIS CLIENT DOES NOT RESET. Going to windowed mode or changing a graphics option makes it
     * release the current device and create a NEW one -- the log shows device #1, #2 and #3 in
     * one session and `device reset` not once, which is why hooking Reset never helped.
     *
     * A D3D9 texture holds a reference to the device that made it. So while we kept ours, the
     * client's Release did not destroy anything: it sat waiting for a device it could not free,
     * with the render thread stopped. That is the hang -- presents fell to zero while our own
     * watcher thread carried on logging, which is exactly what the log shows at the moment the
     * mode change was attempted.
     *
     * Dropping it when a new device appears is the earliest point we can: by the time a frame
     * arrives on the new device the client has already been stuck. The next frame recreates it.
     */
    if (g_texture) {
        IDirect3DTexture9_Release(g_texture);
        g_texture = NULL;
        g_texture_dev = NULL;
        g_last_seq = 0;
        log_line("new device created; released the previous device's texture");
    }

    /* Log EVERY device with its pointer and window. The previous version only described the
     * first one, so a second device -- the likeliest way for the client to end up rendering
     * somewhere we cannot see -- was a single line with nothing in it to correlate. */
    log_line("device #%u created: %p (%s, %lux%lu, hwnd %p)", ++g_device_count, (void *)*out,
             (pp && pp->Windowed) ? "windowed" : "fullscreen",
             pp ? pp->BackBufferWidth : 0, pp ? pp->BackBufferHeight : 0,
             (void *)((pp && pp->hDeviceWindow) ? pp->hDeviceWindow : focus));

    /* Hook every device, not only the first.
     *
     * Normally redundant, because all D3D9 devices share one vtable and the first patch
     * already covers the rest -- hook_vtable_once() reports that and changes nothing. It is
     * NOT redundant if d3d9.dll was unloaded and reloaded in between, which restores the
     * vtable from the file image and silently unhooks us. */
    g_present_slot = vtable_slot(*out, VT_DEVICE_PRESENT);
    if (hook_vtable_once(*out, VT_DEVICE_PRESENT, my_Present, (void **)&real_Present))
        log_line("Present hooked (device #%u)", g_device_count);
    if (hook_vtable_once(*out, VT_DEVICE_RESET, my_Reset, (void **)&real_Reset))
        log_line("Reset hooked (device #%u)", g_device_count);
    /* Note when reading the counter: our own overlay_frame() ends a scene per presented frame,
     * so while the device present path is alive this runs one ahead of the client's own use.
     * In the case being investigated that path is dead, so nothing of ours inflates it. */
    g_endscene_slot = vtable_slot(*out, VT_DEVICE_ENDSCENE);
    if (hook_vtable_once(*out, VT_DEVICE_ENDSCENE, my_EndScene, (void **)&real_EndScene))
        log_line("EndScene hooked (device #%u, counting only)", g_device_count);
    hook_swapchain_present(*out);

    if (!g_device) {
        g_device = *out;
        /* hDeviceWindow is the surface the client actually presents to; fall back to the
         * focus window it passed us if the presentation parameters leave it null. */
        ensure_wndproc((pp && pp->hDeviceWindow) ? pp->hDeviceWindow : focus);
    }
    return hr;
}

static IDirect3D9 *WINAPI my_Direct3DCreate9(UINT sdk)
{
    IDirect3D9 *d3d = real_Direct3DCreate9(sdk);

    /* Log every call, and hook every object returned.
     *
     * The previous version did both only once, guarded on real_CreateDevice being unset. A
     * second call therefore produced NO log line and NO hook -- so "the client only creates
     * one D3D9 object" was never evidence, merely the absence of any. */
    log_line("Direct3DCreate9 #%u (sdk %u) -> %p", ++g_d3d_count, sdk, (void *)d3d);
    /* Also started here, not only from Present: if Present is never called, the watcher is the
     * only thing that would say so, and it must not depend on the symptom it reports. */
    start_module_watcher();
    if (!d3d)
        return NULL;

    if (hook_vtable_once(d3d, VT_D3D9_CREATEDEVICE, my_CreateDevice, (void **)&real_CreateDevice))
        log_line("CreateDevice hooked (object #%u)", g_d3d_count);
    return d3d;
}

/* ------------------------------------------------------------- IAT patch */

/* Redirect one imported function in `module`'s import table. Returns the original, or NULL. */
/* THIS READS ANOTHER MODULE'S PE HEADERS, AND THAT MODULE CAN GO AWAY UNDER IT.
 *
 * The very first line dereferences the module base to check the DOS signature, and that is
 * exactly where Alt+Enter was killing the client:
 *
 *     *** FAULT 1: 0xC0000005 at 718634F5 in DSETUP.dll -- reading address 69B10000
 *
 * 69B10000 is 64 KB aligned: a module BASE. Switching display mode makes the D3D runtime load
 * and unload driver DLLs, and our watcher thread walks the module list and patches import
 * tables on a timer. A module that unloads between the snapshot and this read leaves us reading
 * an address that is no longer mapped.
 *
 * The caller now pins each module for the duration, which closes the window in the normal case.
 * This __except is the backstop for the rest of it: a snapshot entry can be stale before we get
 * to pin it, and no amount of ordering fixes that -- the only correct response to "the memory
 * I was told to read is gone" is to skip that module, not to take the process down with us.
 */
static void *hook_iat_unguarded(HMODULE module, const char *dll, const char *func,
                                void *replacement);

static void *hook_iat(HMODULE module, const char *dll, const char *func, void *replacement)
{
    void *previous = NULL;

    /* Raised only for as long as the guarded read runs, and lowered on both ways out: the normal
     * return and the fault. It used to be raised inside the __try and never lowered, so from the
     * first call at load it stayed set for the life of the process -- and the crash logger, which
     * ignores faults while it is set, ignored every real one from then on. */
    InterlockedIncrement(&g_in_guarded_read);
    __try {
        previous = hook_iat_unguarded(module, dll, func, replacement);
    } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ||
                GetExceptionCode() == EXCEPTION_IN_PAGE_ERROR
                    ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) {
        previous = NULL;            /* it unloaded while we were reading it */
    }
    InterlockedDecrement(&g_in_guarded_read);
    return previous;
}

static void *hook_iat_unguarded(HMODULE module, const char *dll, const char *func,
                                void *replacement)
{
    IMAGE_DOS_HEADER *dos = (IMAGE_DOS_HEADER *)module;
    IMAGE_NT_HEADERS *nt;
    IMAGE_IMPORT_DESCRIPTOR *imp;
    DWORD rva;

    if (!module || dos->e_magic != IMAGE_DOS_SIGNATURE)
        return NULL;
    nt = (IMAGE_NT_HEADERS *)((BYTE *)module + dos->e_lfanew);
    if (nt->Signature != IMAGE_NT_SIGNATURE)
        return NULL;
    rva = nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT].VirtualAddress;
    if (!rva)
        return NULL;

    for (imp = (IMAGE_IMPORT_DESCRIPTOR *)((BYTE *)module + rva); imp->Name; imp++) {
        const char *name = (const char *)((BYTE *)module + imp->Name);
        IMAGE_THUNK_DATA *orig, *bound;

        if (lstrcmpiA(name, dll) != 0)
            continue;

        /* Fall back to matching by ADDRESS when the name table is unavailable.
         *
         * OriginalFirstThunk carries the names, but it is 0 in a bound import -- which is how
         * Engine.dll ships. Walking it then reads the DOS header as if it were a thunk array
         * and finds nothing, which is why the connect() hook silently failed while the
         * identical technique worked on L2.exe. Resolving the real function and looking for a
         * thunk that already points at it needs no name table at all. */
        if (!imp->OriginalFirstThunk) {
            HMODULE target = GetModuleHandleA(dll);
            void *real = target ? (void *)GetProcAddress(target, func) : NULL;
            if (!real)
                return NULL;
            bound = (IMAGE_THUNK_DATA *)((BYTE *)module + imp->FirstThunk);
            for (; bound->u1.Function; bound++) {
                void *previous;
                DWORD old;
                if ((void *)bound->u1.Function != real)
                    continue;
                if (!VirtualProtect(&bound->u1.Function, sizeof(void *), PAGE_READWRITE, &old))
                    return NULL;
                previous = (void *)bound->u1.Function;
                bound->u1.Function = (ULONG_PTR)replacement;
                VirtualProtect(&bound->u1.Function, sizeof(void *), old, &old);
                return previous;
            }
            continue;
        }

        orig = (IMAGE_THUNK_DATA *)((BYTE *)module + imp->OriginalFirstThunk);
        bound = (IMAGE_THUNK_DATA *)((BYTE *)module + imp->FirstThunk);
        for (; orig->u1.AddressOfData; orig++, bound++) {
            IMAGE_IMPORT_BY_NAME *byname;
            void *previous;
            DWORD old;

            if (IMAGE_SNAP_BY_ORDINAL(orig->u1.Ordinal))
                continue;
            byname = (IMAGE_IMPORT_BY_NAME *)((BYTE *)module + orig->u1.AddressOfData);
            if (lstrcmpA((const char *)byname->Name, func) != 0)
                continue;
            if (!VirtualProtect(&bound->u1.Function, sizeof(void *), PAGE_READWRITE, &old))
                return NULL;
            previous = (void *)bound->u1.Function;
            bound->u1.Function = (ULONG_PTR)replacement;
            VirtualProtect(&bound->u1.Function, sizeof(void *), old, &old);
            return previous;
        }
    }
    return NULL;
}

/* Hook Direct3DCreate9 wherever it is imported, not just in L2.exe.
 *
 * This is the correction to the assumption in the header comment. L2.exe is not the only
 * module in this client that imports Direct3DCreate9 -- D3DDrv.dll, which is UE2's Direct3D
 * render driver, imports it too:
 *
 *     E:\Lineage II\system>  strings D3DDrv.dll | findstr Direct3DCreate9
 *
 * A device created through D3DDrv's own import never passed through our hook, so we never saw
 * its object, never patched its vtable, and drew into a device that had stopped presenting.
 * Hooking one module's imports only works when you know that module makes the call.
 *
 * Idempotent, and safe to run repeatedly: hook_iat returns what the thunk held, and a thunk
 * that already holds our function is left alone rather than being recorded as the original. */
static void hook_client_imports(const char *why)
{
    HANDLE snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, GetCurrentProcessId());
    MODULEENTRY32 me;

    if (snap == INVALID_HANDLE_VALUE)
        return;
    me.dwSize = sizeof(me);
    if (Module32First(snap, &me)) {
        do {
            void *previous;
            HMODULE pin = NULL;

            if (me.hModule == g_self)
                continue;               /* our own imports are not the client's */

            /* Leave the anti-cheat alone. npkcrypt/npgg are GameGuard, which is also in this
             * process and also reads the keyboard -- for its own purposes, not to move the
             * character. Answering ITS questions with our own idea of the truth gains nothing
             * and gives an integrity checker something to find. It is almost certainly what
             * restores the D3D9 vtable, so it is demonstrably paying attention. */
            if (StrStrIA_local(me.szModule, "npk") || StrStrIA_local(me.szModule, "npgg"))
                continue;

            /* PIN IT. A snapshot is a list of modules that were loaded when it was taken,
             * and this walk runs on a timer from another thread -- so by the time we read a
             * module's headers it may already be gone. Taking a reference keeps it mapped for
             * as long as we are inside it, and is what turns "reading address 69B10000" from a
             * crash into a module we simply do not patch this time round.
             *
             * A module that has already gone fails here and is skipped, which is the correct
             * outcome and the reason this is the first thing in the loop. */
            if (!GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
                                    (LPCSTR)me.modBaseAddr, &pin) || !pin)
                continue;

            previous = hook_iat(me.hModule, "d3d9.dll", "Direct3DCreate9", my_Direct3DCreate9);
            if (previous && previous != (void *)my_Direct3DCreate9) {
                real_Direct3DCreate9 = (PFN_Direct3DCreate9)previous;
                log_line("hooked Direct3DCreate9 in %s (%s)", me.szModule, why);
            }

#ifndef MYTHIC_NO_CRYPT
            /* NWindow.DLL is the one that polls, but hook wherever they are imported for the
             * same reason as above: knowing which module asks is not the same as guessing.
             *
             * NONE OF THIS ON MythicLand. These input hooks exist ONLY to feed clicks/keys to
             * the in-game overlay panel and to mask the panel's own synthesised input. The bot
             * uses an external window and injects packets (not input), so it needs none of them
             * -- and patching GetKeyState/GetAsyncKeyState/DirectInput across every module that
             * imports them, then answering on the client's hot input path millions of times a
             * session, is exactly the kind of dead-weight footprint we are removing. */
            previous = hook_iat(me.hModule, "user32.dll", "GetKeyState", my_GetKeyState);
            if (previous && previous != (void *)my_GetKeyState) {
                real_GetKeyState = (PFN_GetKeyState)previous;
                log_line("hooked GetKeyState in %s (%s)", me.szModule, why);
            }
            previous = hook_iat(me.hModule, "user32.dll", "GetAsyncKeyState",
                                my_GetAsyncKeyState);
            if (previous && previous != (void *)my_GetAsyncKeyState) {
                real_GetAsyncKeyState = (PFN_GetAsyncKeyState)previous;
                log_line("hooked GetAsyncKeyState in %s (%s)", me.szModule, why);
            }
            previous = hook_iat(me.hModule, "user32.dll", "GetKeyboardState",
                                my_GetKeyboardState);
            if (previous && previous != (void *)my_GetKeyboardState) {
                real_GetKeyboardState = (PFN_GetKeyboardState)previous;
                log_line("hooked GetKeyboardState in %s (%s)", me.szModule, why);
            }

            /* The one that actually mattered. WinDrv.DLL -- UE2's Windows driver -- reads the
             * mouse through DirectInput, below the message queue and below user32 entirely. */
            previous = hook_iat(me.hModule, "dinput8.dll", "DirectInput8Create",
                                my_DirectInput8Create);
            if (previous && previous != (void *)my_DirectInput8Create) {
                real_DirectInput8Create = (PFN_DirectInput8Create)previous;
                log_line("hooked DirectInput8Create in %s (%s)", me.szModule, why);
            }
#endif

            FreeLibrary(pin);           /* it may unload freely again from here */
        } while (Module32Next(snap, &me));
    }
    CloseHandle(snap);
}

/* Is the hook we installed still installed?
 *
 * IT IS NOT. This is the answer to the overlay bug, measured on 2026-08-01:
 *
 *     08:59:24  device Present hook was REMOVED (slot holds 6D4511D0) - reinstalling
 *
 * Something restores d3d9.dll's vtable as the character enters the world, putting back the
 * original function and taking our overlay with it. The address it holds afterwards is inside
 * d3d9.dll, and d3d9.dll is still loaded at the same base, so the slot is being rewritten
 * rather than the image being replaced. Every hook on that vtable goes at once -- EndScene
 * stopped counting in the same second.
 *
 * That is why the panel drew at the login screen and vanished in game, why the marker quad
 * vanished with it, and why no reset, no second device and no swap chain change ever showed up
 * in the log: nothing was wrong with the drawing. We were simply no longer being called.
 *
 * Reinstalling is both the proof and the fix. It has held for minutes of play. What is doing
 * the restoring is still unknown, and the log line is deliberately loud so we learn whether it
 * happens once per session or on every zone load. */
/* THIS SLOT IS NOT IN A MODULE IMAGE, and a build that assumed otherwise broke the overlay.
 *
 * I added a check here requiring the vtable slot to live inside a loaded module, on the theory
 * that a heap vtable belongs to an object whose lifetime we do not control. The check is
 * FALSE for this client -- and because it gated the re-assertion, the Present hook was removed
 * once as it always is and never put back. The overlay died in game, presents stopped being
 * counted, and Alt+Enter crashed again because the texture release lives in the Present path
 * that was no longer being called. One guess, three symptoms.
 *
 * The Alt+Enter crash turned out to be the texture held across the mode switch, not this. So
 * the guard was protecting against a problem I had invented, at the cost of one that was real.
 *
 * What was actually wanted is fault safety, not a policy: if the memory has gone, skip this
 * round instead of taking the process down. That is what verify_hooks does now.
 */

/* Are we inside the window around a display-mode change?
 *
 * One function so that the log and the behaviour cannot drift apart. The first version of this
 * had the stand-down inside verify_hooks and the breadcrumb outside it, so the log cheerfully
 * printed "verify_hooks + module walk" for ticks that had done neither -- an instrument that
 * reports the intention rather than the action, which is how two rounds were spent already.
 */
static int mode_change_in_flight(void)
{
    /* Long enough to cover the switch, short enough that a HUD which vanished for it is
     * back before the player has finished noticing. Three seconds was chosen when this was a
     * diagnostic; as shipped behaviour it is far too long. */
    return g_mode_change_at && (GetTickCount() - g_mode_change_at) < 900u;
}

static void verify_hooks_unguarded(void);

static void verify_hooks(void)
{
    /* Fault-safe rather than policy-gated: read and write the slots, and if that memory has
     * gone, skip this round. This is the guarantee the module check was reaching for, without
     * refusing to do the job when the assumption behind it does not hold. The crash logger's
     * flag is raised and lowered around the read, as in hook_iat. */
    InterlockedIncrement(&g_in_guarded_read);
    __try {
        verify_hooks_unguarded();
    } __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ||
                GetExceptionCode() == EXCEPTION_IN_PAGE_ERROR
                    ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) {
        /* nothing: the vtable moved or went away, try again next tick */
    }
    InterlockedDecrement(&g_in_guarded_read);
}

static void verify_hooks_unguarded(void)
{
    if (g_off_verify)
        return;

    /* If d3d9.dll has been unloaded the vtable memory is unmapped and reading it would fault.
     * A reload also restores the slot from the file image, which is one way to lose a hook. */
    if (!GetModuleHandleA("d3d9.dll"))
        return;

    /* STAND DOWN WHILE THE DISPLAY MODE IS CHANGING. The runtime is tearing down and rebuilding
     * devices and swap chains through this window, and putting our function pointer back ten
     * times a second while it does is the one thing this DLL does that the client cannot see
     * coming. Losing the overlay for a moment during a mode switch costs nothing; the frame
     * after it is redrawn anyway. */
    if (mode_change_in_flight())
        return;

    if (g_present_slot && *g_present_slot != (void *)my_Present) {
        log_line("device Present hook was REMOVED (slot holds %p) - reinstalling",
                 *g_present_slot);
        real_Present = (PFN_Present)*g_present_slot;
        write_slot(g_present_slot, my_Present);
    }
    if (g_sc_present_slot && *g_sc_present_slot != (void *)my_sc_present) {
        log_line("swapchain Present hook was REMOVED (slot holds %p) - reinstalling",
                 *g_sc_present_slot);
        real_sc_present = (PFN_SCPresent)*g_sc_present_slot;
        write_slot(g_sc_present_slot, my_sc_present);
    }
    /* Counting only, but it goes with the others and its silence was itself a clue: EndScene
     * froze at 760 in the same second Present was restored, which is what identified this as
     * one event on one vtable rather than three separate failures. */
    if (g_endscene_slot && *g_endscene_slot != (void *)my_EndScene) {
        real_EndScene = (PFN_EndScene)*g_endscene_slot;
        write_slot(g_endscene_slot, my_EndScene);
    }
}

/* Case-insensitive substring, written out rather than pulling in shlwapi for one call. */
static int StrStrIA_local(const char *haystack, const char *needle)
{
    for (; *haystack; haystack++) {
        const char *h = haystack, *n = needle;
        while (*n && *h &&
               ((*h | 0x20) == (*n | 0x20)))
            h++, n++;
        if (!*n)
            return 1;
    }
    return 0;
}

/* Which rendering DLLs are loaded, logged whenever the set changes.
 *
 * UE2 picks its render device at runtime and can carry more than one. If the world is drawn by
 * a driver that is not D3D9, no amount of D3D9 hooking will ever see it -- and the moment that
 * DLL appears is the moment worth knowing about. */
static void log_graphics_modules(void)
{
    static char previous[512];
    char now[512];
    HANDLE snap;
    MODULEENTRY32 me;
    int n = 0;

    now[0] = '\0';
    snap = CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, GetCurrentProcessId());
    if (snap == INVALID_HANDLE_VALUE)
        return;
    me.dwSize = sizeof(me);
    if (Module32First(snap, &me)) {
        do {
            const char *m = me.szModule;
            /* Anything that could plausibly be putting pixels on the screen. */
            if (!(StrStrIA_local(m, "d3d") || StrStrIA_local(m, "drv") ||
                  StrStrIA_local(m, "opengl") || StrStrIA_local(m, "vulkan") ||
                  StrStrIA_local(m, "dxgi") || StrStrIA_local(m, "ddraw")))
                continue;
            if (n + (int)lstrlenA(m) + 2 >= (int)sizeof(now))
                break;
            if (n)
                n += wsprintfA(now + n, " ");
            n += wsprintfA(now + n, "%s", m);
        } while (Module32Next(snap, &me));
    }
    CloseHandle(snap);

    if (lstrcmpA(now, previous) != 0) {
        lstrcpynA(previous, now, sizeof(previous));
        log_line("graphics modules: %s", now[0] ? now : "(none)");
    }
}

/* Modules that arrive later still have to be caught.
 *
 * UE2 loads its render driver by name at runtime rather than importing it, so D3DDrv.dll is
 * not necessarily mapped when this DLL initialises. Polling beats hooking LoadLibrary here:
 * the load goes through whichever module Core.dll happens to call it from, so there is no one
 * import table to patch, and a missed load is the entire bug.
 *
 * A snapshot twice a second is nothing next to a game loop, and this thread does nothing else. */
static DWORD WINAPI module_watcher(LPVOID unused)
{
    unsigned int tick = 0;
    unsigned int last_present = 0, last_sc = 0, last_end = 0;

    (void)unused;
    for (;;) {
        /* 100 ms, because this interval is now how long the overlay is missing after something
         * restores the vtable -- six frames rather than thirty. verify_hooks() is two pointer
         * comparisons; the expensive module snapshot stays at half a second. */
        Sleep(100);

        /* l2chill.off SILENCES THIS THREAD COMPLETELY, and that is the point of it.
         *
         * It used to stop only the drawing, which made it useless as an experiment: the thing
         * most likely to be at fault -- rewriting vtable slots ten times a second and walking
         * every module's import table twice a second, while the display mode changes underneath
         * -- carried on regardless. With the switch on, this DLL forwards its exports and does
         * nothing else, so a crash that still happens is provably not ours. */
        if (g_overlay_off) {
            if (++tick % 50u == 0u)
                log_line("watch: idle (l2chill.off)");
            continue;
        }

        if (g_mode_change_seen && g_walk_logged < 40) {
            g_walk_logged++;
            log_line("watcher tick %u: %s", tick,
                     mode_change_in_flight() ? "STOOD DOWN (mode change)" : "working");
        }
        verify_hooks();
        di_bootstrap();       /* cheap once done; retries until dinput8.dll exists */
        /* The module walk stands down through a mode change for the same reason verify_hooks
         * does: the display driver loads and unloads DLLs across it, and reading a module's PE
         * headers while that is happening is what produced the one fault we did capture. The
         * pin and the __except make that survivable; not being in there at all makes it moot,
         * and a hook installed 900 ms later is still installed in time. */
        if (tick % 5u == 0u && !mode_change_in_flight() && !g_off_walk)
            hook_client_imports("late load");


        /* A heartbeat that does not depend on being called by the client.
         *
         * This is the instrument the last two builds were missing. A heartbeat inside Present
         * cannot report that Present has stopped -- it simply stops printing, which looks
         * identical to a client that has closed, a hook that never installed, and a log that
         * is not being written. From out here, silence is a number that does not change, and
         * that is a fact rather than an absence. */
        if (++tick % 50u == 0u) {   /* five seconds */
            log_graphics_modules();
            log_line("watch: present %u (+%u), swapchain %u (+%u), endscene %u (+%u), uploads %u",
                     g_present_count, g_present_count - last_present,
                     g_sc_present_count, g_sc_present_count - last_sc,
                     g_endscene_count, g_endscene_count - last_end,
                     g_upload_count);
            last_present = g_present_count;
            last_sc = g_sc_present_count;
            last_end = g_endscene_count;
        }
    }
}

/* ---------------------------------------------------------------- crash and A/B
 *
 * "It crashes on alt-tab" has been guessed at twice and both guesses were wrong -- the device
 * check I added did not fire, and the log simply stops mid-frame with no reset and no error.
 * Guessing a third time is not a plan. These two turn the question into an answer.
 */

/* WHERE it died. Windows unwinds a crashing process without telling anyone which code was
 * running; this writes the exception, the faulting address, and THE MODULE THAT ADDRESS IS IN,
 * which is the part that matters -- our DLL, d3d9, or the client's own engine are three
 * different bugs and they are indistinguishable from "the game closed". */
/* Which module an address belongs to. That is the whole question: our DLL, d3d9, or the
 * client's own engine are three different bugs and all three read as "the game closed". */
static void module_of(void *at, char *out, int cap, unsigned int *rva)
{
    HMODULE mod = NULL;
    const char *base;

    out[0] = '\0';
    if (rva)
        *rva = 0;
    if (!at)
        return;
    if (!GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS |
                            GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                            (LPCSTR)at, &mod) || !mod)
        return;
    /* THE OFFSET WITHIN THE MODULE, not just its name. A DLL is relocated at load -- ours went
     * to 0x71800000 against a preferred base of 0x10000000 -- so the raw address means nothing
     * next to a linker map. The RVA does: dsetup.map resolves it to a function directly, which
     * is the difference between "somewhere in our DLL" and a line to read. */
    if (rva)
        *rva = (unsigned int)((BYTE *)at - (BYTE *)mod);
    if (GetModuleFileNameA(mod, out, cap) == 0)
        return;
    base = strrchr(out, '\\');
    if (base)
        MoveMemory(out, base + 1, lstrlenA(base + 1) + 1);
}

static int g_veh_logged;

/* A VECTORED handler, because SetUnhandledExceptionFilter DID NOT WORK.
 *
 * Ours was installed at DLL_PROCESS_ATTACH, which is early -- and UE2 installs its own filter
 * afterwards, replacing it. Two crashes went by with no "*** CRASH" line for that reason.
 * A vectored handler runs BEFORE any SEH frame and cannot be replaced by anything the client
 * does later, so this one actually fires.
 *
 * It sees FIRST-CHANCE exceptions, including ones the client catches and handles perfectly
 * normally, so it never swallows anything and never judges: it logs the first few and gets out
 * of the way. The one that matters is the last line in the file.
 */
static LONG CALLBACK crash_logger(EXCEPTION_POINTERS *ep)
{
    DWORD code;
    void *at;
    unsigned int rva = 0;
    char name[MAX_PATH];

    if (!ep || !ep->ExceptionRecord || g_veh_logged >= 8)
        return EXCEPTION_CONTINUE_SEARCH;

    /* OUR OWN DELIBERATE FAULTS ARE NOT CRASHES. safe_counter and scan_for_out_key fault by
     * design -- reading a page the client may already have freed, and walking the address space
     * -- and both swallow it in a __try. So do hook_iat and verify_hooks. A vectored handler
     * sees all of them first-chance, and logging them spends the eight-line budget on conditions
     * that were handled, leaving nothing for the crash it exists to catch. That is the
     * instrument reporting the intention rather than the action, which has cost two rounds
     * already. */
    if (g_in_guarded_read)
        return EXCEPTION_CONTINUE_SEARCH;

    code = ep->ExceptionRecord->ExceptionCode;
    /* NOT stack overflow. The only thing to do with one is get off the stack, and log_line puts
     * about 1.3 KB on it -- on a thread that has just run out, in a client whose main stack is
     * 1 MiB. Reporting it would be the second fault, not the diagnosis. */
    if (code == EXCEPTION_STACK_OVERFLOW)
        return EXCEPTION_CONTINUE_SEARCH;
    /* Only the ones that kill a process. C++ exceptions (0xE06D7363) and the debugger's own
     * codes are normal traffic here and would bury the answer. */
    if (code != EXCEPTION_ACCESS_VIOLATION && code != EXCEPTION_STACK_OVERFLOW &&
        code != EXCEPTION_ILLEGAL_INSTRUCTION && code != EXCEPTION_PRIV_INSTRUCTION &&
        code != EXCEPTION_INT_DIVIDE_BY_ZERO)
        return EXCEPTION_CONTINUE_SEARCH;

    g_veh_logged++;
    at = ep->ExceptionRecord->ExceptionAddress;
    module_of(at, name, MAX_PATH, &rva);

    if (code == EXCEPTION_ACCESS_VIOLATION && ep->ExceptionRecord->NumberParameters >= 2) {
        log_line("*** FAULT %d: 0x%08X at %p (%s+0x%X) -- %s address %p (overlay %s)",
                 g_veh_logged, code, at, name[0] ? name : "<unknown>", rva,
                 ep->ExceptionRecord->ExceptionInformation[0] ? "writing" : "reading",
                 (void *)ep->ExceptionRecord->ExceptionInformation[1],
                 g_overlay_off ? "OFF" : "on");
    } else {
        log_line("*** FAULT %d: 0x%08X at %p (%s+0x%X) (overlay %s)", g_veh_logged, code,
                 at, name[0] ? name : "<unknown>", rva, g_overlay_off ? "OFF" : "on");
    }
    return EXCEPTION_CONTINUE_SEARCH;   /* never swallow one; the client owns its own crashes */
}

static void install_crash_logger(void)
{
    /* Logged, because an instrument that is not installed and one that never fires look the
     * same in a log file -- and the last two rounds were spent reading one as the other. */
    log_line(AddVectoredExceptionHandler(1 /* call us first */, crash_logger)
                 ? "vectored exception handler installed"
                 : "vectored exception handler FAILED to install");
}

/* THE A/B SWITCH. Drop a file called "l2chill.off" beside dsetup.dll and the overlay stops
 * drawing and uploading entirely, while everything else -- the bridge, the packet reading, the
 * keybinds -- carries on. If the client still crashes on alt-tab with this in place, the render
 * path is not the cause and no amount of work there will help. It is one file to create and one
 * to delete, and it answers a question that has cost two rounds already. */
static void read_overlay_switch(void)
{
    char path[MAX_PATH], body[128];
    char *slash;
    HANDLE h;
    DWORD got = 0;

    if (GetModuleFileNameA(g_self, path, MAX_PATH) == 0)
        return;
    slash = strrchr(path, '\\');
    if (!slash)
        return;
    lstrcpyA(slash + 1, "l2chill.off");
    if (GetFileAttributesA(path) == INVALID_FILE_ATTRIBUTES)
        return;

    /* THE FILE'S CONTENTS NOW SELECT WHAT TO DISABLE, because "everything off" answered only
     * the first question. It told us this DLL causes the crash and nothing about which part,
     * and three of the parts stand down together.
     *
     * The evidence that made this necessary: with the watcher and the drawing both standing
     * down through the mode change, it STILL crashed -- so whatever is wrong was already done
     * before the player pressed anything. That is heap corruption's signature, and it leaves
     * exactly two suspects, both of which write into memory owned by other modules on a timer.
     *
     *   (empty)  everything, as before
     *   verify   only the 100ms vtable re-assertion
     *   walk     only the 500ms module/IAT walk
     *   draw     only the overlay upload and draw
     *
     * More than one may be named. A word that is not recognised disables everything, which is
     * the safe reading of a typo.
     */
    body[0] = '\0';
    h = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                    OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h != INVALID_HANDLE_VALUE) {
        if (!ReadFile(h, body, sizeof(body) - 1, &got, NULL))
            got = 0;
        body[got] = '\0';
        CloseHandle(h);
    }

    if (StrStrIA_local(body, "verify") || StrStrIA_local(body, "walk") ||
        StrStrIA_local(body, "draw")) {
        g_off_verify = StrStrIA_local(body, "verify") ? 1 : 0;
        g_off_walk   = StrStrIA_local(body, "walk") ? 1 : 0;
        g_off_draw   = StrStrIA_local(body, "draw") ? 1 : 0;
    } else {
        g_off_verify = g_off_walk = g_off_draw = 1;
        g_overlay_off = 1;          /* the whole-thread idle path, as before */
    }
    log_line("l2chill.off: verify=%s walk=%s draw=%s",
             g_off_verify ? "OFF" : "on", g_off_walk ? "OFF" : "on",
             g_off_draw ? "OFF" : "on");
}

/* Started from the first Present rather than from DllMain: creating a thread while the loader
 * lock is held is how DLLs deadlock, and CreateToolhelp32Snapshot wants that same lock. */
static void start_module_watcher(void)
{
    HANDLE t;

    if (InterlockedCompareExchange(&g_watcher_started, 1, 0) != 0)
        return;
    t = CreateThread(NULL, 0, module_watcher, NULL, 0, NULL);
    if (t)
        CloseHandle(t);
}

/* THE OLD HUD'S WINDOWS, PARKED IN THE CLIENT'S OWN SAVED LAYOUT.
 *
 * THIS IS WHY THREE ROUNDS OF HIDING DID NOT STICK. interface.xdat holds a window's DEFAULT
 * position, and the client only uses that default the first time it ever shows the window.
 * After that it keeps its own WindowsInfo.ini beside L2.exe, reads it over the xdat at startup
 * and rewrites it on exit -- so for every window a player had already opened, our edits were
 * read and then immediately overruled by a file we were not touching. The buff bar, the status
 * frame behind Alt+I and its collapse arrow all had saved coordinates and all came back.
 *
 * Rewritten at every launch, which is what makes it hold: the client loads -20000, nothing
 * moves the window, and it writes -20000 back on the way out. It also repairs itself, which
 * matters because the client rewrites this file every single session -- a one-off edit would
 * have survived exactly until the next exit and looked like a fix.
 *
 * THE LIST MUST MATCH client/tools/l2hidewidgets.py. That one zeroes the sizes in the xdat and
 * this one parks the positions here; a window named in one and not the other half-hides, which
 * is a worse state than either.
 *
 * DONE AT PROCESS ATTACH because the client reads this file when its interface comes up, which
 * is much later -- and because the alternative, the first Present, is already far too late. No
 * library is loaded and nothing is called back into, so the loader lock is not held over
 * anything that could deadlock; the log file on the line above is opened the same way. */
static const char *const g_parked[] = {
    "InventoryWnd", "MagicSkillWnd", "ActionWnd", "MacroListWnd", "QuestListWnd",
    "AbnormalStatusWnd", "PetStatusWnd", "SummonedStatusWnd", "PetWnd", "SummonedWnd",
    "ShortcutWnd", "StatusWnd", "DetailStatusWnd", "RadarWnd", "RadarContainerWnd",
    "MainWnd", "MenuWnd",
    /* The chat, the NPC shop and the exchange. All three now have a panel window that draws the
     * same thing, which is what moved them from "the client's job" to "a second copy". They are
     * also in l2hidewidgets.py's WINDOWS and STATELESS -- the two lists MUST agree, because a
     * window parked here and left full-size in the xdat half-hides, which is worse than either. */
    "ChatWnd", "ChatFilterWnd", "ShopWnd", "MultiSellWnd",
    /* The floating damage text. It has no saved section today -- it is not a window anybody
     * opens or drags, so the client has never had a position to write down for it -- and it is
     * here anyway, because the rule above is that the two lists agree and the cost of an entry
     * that never matches anything is nothing. The alternative is remembering, months from now,
     * why exactly one name is in the xdat list and not this one. */
    "movingtext"
};

/* Exact, whole-name match. "ShortcutWnd" must NOT swallow ShortcutWndVertical,
 * ShortcutWndHorizontal or ShortcutWndJoypad -- those are the client's alternative bar layouts
 * and a prefix test would have parked all of them by accident. */
static int is_parked(const char *name, int len)
{
    unsigned int i;
    for (i = 0; i < sizeof(g_parked) / sizeof(g_parked[0]); i++) {
        if ((int)lstrlenA(g_parked[i]) == len &&
            CompareStringA(LOCALE_INVARIANT, 0, g_parked[i], len, name, len) == CSTR_EQUAL)
            return 1;
    }
    return 0;
}

/* IS THIS FILE STILL AN INI, or is it the wreckage of a client that died while writing one?
 *
 * THE MORNING THIS EXISTS FOR. On 2026-08-04 the client was killed at 01:05:36 while saving its
 * state on exit and left WindowsInfo.ini eighty bytes short. Every launch afterwards read the
 * truncated file, corrupted its own heap and died about a second into the world -- which killed it
 * while it was writing the file again. The damage caused the crash and the crash preserved the
 * damage, so relaunching could never escape it, and neither could swapping our DLL for the stock
 * one, reverting the panel, or reinstalling an older build. It was a FILE, and files survive all
 * of that. It cost nine crashes and most of a morning to find.
 *
 * We are the right place to catch it: this function already opens the file on every launch, before
 * the client has read it.
 *
 * WHAT COUNTS AS SANE is deliberately narrow, because this format is narrow -- section headers in
 * brackets and integer key=value pairs, nothing else. A truncation usually lands mid-token and
 * fails one of these.
 *
 * IT CANNOT CATCH EVERY TRUNCATION and does not pretend to: a file cut after "posX=12" is still
 * well-formed and simply says the wrong thing, which is a wrong window position rather than a
 * crash. What it catches is the shape that kills -- a half-written line -- and the recovery is
 * cheap enough that a false positive costs the player their window positions once.
 */
static int windowsinfo_is_sane(const char *s, int len)
{
    int i = 0, section = 0;

    while (i < len) {
        int start = i, blen;

        while (i < len && s[i] != '\n')
            i++;
        blen = i - start;
        if (i < len)
            i++;
        while (blen > 0 && (s[start + blen - 1] == '\r' || s[start + blen - 1] == ' '))
            blen--;

        if (blen == 0)
            continue;                             /* blank lines separate sections */

        if (s[start] == '[') {
            /* "[Name]" -- and a truncation that stops inside a header loses the bracket. */
            if (blen < 3 || s[start + blen - 1] != ']')
                return 0;
            section = 1;
            continue;
        }

        /* Every other line is key=value, and a value here is always an integer: width, height,
         * posX, posY. A key before any section header means the file starts mid-record. */
        {
            int eq = -1, k;
            for (k = 0; k < blen; k++) {
                if (s[start + k] == '=') { eq = k; break; }
            }
            if (eq <= 0 || !section)
                return 0;
            if (eq + 1 >= blen)
                return 0;                         /* "posX=" with nothing after it */
            for (k = eq + 1; k < blen; k++) {
                const char c = s[start + k];
                if (c == '-' && k == eq + 1)
                    continue;
                if (c < '0' || c > '9')
                    return 0;
            }
        }
    }
    return 1;
}

static void park_old_windows(const char *exe_path)
{
    static char in[128 * 1024];
    static char out[192 * 1024];
    char path[MAX_PATH];
    HANDLE f;
    DWORD got = 0, wrote = 0;
    int n, o = 0, i, parked = 0;
    unsigned int k;
    int seen[sizeof(g_parked) / sizeof(g_parked[0])];

    for (k = 0; k < sizeof(g_parked) / sizeof(g_parked[0]); k++)
        seen[k] = 0;

    lstrcpynA(path, exe_path, MAX_PATH);
    for (n = lstrlenA(path); n > 0; n--) {
        if (path[n - 1] == '\\' || path[n - 1] == '/') {
            path[n] = '\0';
            break;
        }
    }
    if (n <= 0)
        return;
    lstrcatA(path, "WindowsInfo.ini");

#ifdef MYTHIC_NO_CRYPT
    /* MythicLand: the native HUD is the ONLY HUD -- no CEF overlay replaces these windows, so
     * parking them off-screen (-20000) just makes them vanish. Most visibly the SUMMON window:
     * PetStatusWnd/SummonedWnd are in g_parked, so double-clicking a summon opened its window at
     * -20000 and it never showed. Clear a WindowsInfo.ini that still carries OUR parked -20000
     * entries so the client rebuilds default on-screen positions -- but only then, so once it's
     * cleaned the player's own HUD layout is respected on later launches. */
    f = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (f != INVALID_HANDLE_VALUE) {
        got = 0;
        if (ReadFile(f, in, sizeof(in) - 1, &got, NULL) && got) {
            int p, parked_found = 0;
            in[got] = 0;
            for (p = 0; p + 6 <= (int)got; p++)
                if (in[p] == '-' && in[p + 1] == '2' && in[p + 2] == '0' &&
                    in[p + 3] == '0' && in[p + 4] == '0' && in[p + 5] == '0') {
                    parked_found = 1;
                    break;
                }
            CloseHandle(f);
            if (parked_found) {
                DeleteFileA(path);
                log_line("MYTHIC_NO_CRYPT: cleared parked WindowsInfo.ini -- native HUD (summon window) restored");
            }
        } else {
            CloseHandle(f);
        }
    }
    return;
#endif

    f = CreateFileA(path, GENERIC_READ, FILE_SHARE_READ, NULL, OPEN_EXISTING,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) {
        /* Absent is the normal state for a client that has never been closed cleanly. The
         * client writes it at exit and the xdat defaults hold until then, so there is nothing
         * to repair and nothing to warn about. */
        return;
    }
    if (!ReadFile(f, in, sizeof(in) - 1, &got, NULL))
        got = 0;
    CloseHandle(f);
    if (!got || got >= sizeof(in) - 1) {
        log_line("WindowsInfo.ini is empty or larger than expected (%lu bytes); left alone", got);
        return;
    }
    in[got] = '\0';

    /* DID THE LAST LAUNCH GET OUT ALIVE?
     *
     * THIS IS THE CHECK THAT WOULD HAVE SAVED THE MORNING, and the syntax test below would not
     * have: the file that crashed the client nine times parses perfectly. It was not malformed,
     * it was INCOMPLETE -- the client had been killed while writing it and lost eighty bytes at a
     * line boundary, which leaves something that reads as valid and makes the client fall over.
     * No amount of looking at the bytes distinguishes it from a good file. I checked.
     *
     * So this asks a different question. A marker is dropped here and removed on DLL_PROCESS_DETACH,
     * which runs when the client exits normally and does not run when it dies. Finding the marker
     * still present means the previous launch ended badly -- and since a client that dies is
     * usually a client that died WRITING this file, the file is moved aside and the client is
     * allowed to rebuild it.
     *
     * THE FALSE POSITIVE IS CHEAP AND THE FALSE NEGATIVE IS NOT. Killing the client from Task
     * Manager, or a crash that had nothing to do with this file, costs the player their window
     * positions once. Getting it wrong the other way costs what it cost on 2026-08-04: every
     * launch dying a second into the world, with no way out by relaunching, and the damage
     * surviving a DLL swap, a panel revert and a full reinstall of the previous build. */
    {
        char marker[MAX_PATH];
        HANDLE mh;
        int stale = 0;

        /* ONE MARKER PER PROCESS, because the owner runs two clients at once and a single shared
         * marker cannot tell "the last launch died" from "another client is still running". It
         * could not, and the guard fired on every second launch, moving a perfectly good
         * WindowsInfo.ini aside each time -- which is what "after closing 2 clients, windowsinfo
         * is broken" turned out to be. The guard was working; it was answering the wrong question.
         *
         * The pid in the name makes the question answerable: a marker whose process is GONE is a
         * launch that ended without reaching DLL_PROCESS_DETACH. A marker whose process is alive
         * is the other client, and is left alone.
         *
         * PID REUSE could in principle make a dead launch look alive. Windows would have to hand
         * the same id to something else between two launches; the cost if it happens is one
         * missed recovery, and the recovery is still one deletion by hand. */
        wsprintfA(marker, "%s.%lu.lock", path, GetCurrentProcessId());

        {
            WIN32_FIND_DATAA fd;
            char glob[MAX_PATH];
            HANDLE h;

            wsprintfA(glob, "%s.*.lock", path);
            h = FindFirstFileA(glob, &fd);
            if (h != INVALID_HANDLE_VALUE) {
                do {
                    DWORD pid = 0;
                    const char *dot = fd.cFileName;
                    const char *last = 0;
                    int c;

                    /* "WindowsInfo.ini.<pid>.lock" -- the number between the final two dots. */
                    for (c = 0; dot[c]; c++)
                        if (dot[c] == '.' && dot[c + 1] >= '0' && dot[c + 1] <= '9')
                            last = dot + c + 1;
                    for (c = 0; last && last[c] >= '0' && last[c] <= '9'; c++)
                        pid = pid * 10 + (DWORD)(last[c] - '0');
                    if (!pid || pid == GetCurrentProcessId())
                        continue;

                    {
                        HANDLE ph = OpenProcess(SYNCHRONIZE, FALSE, pid);
                        if (ph) {
                            CloseHandle(ph);        /* that client is still playing */
                        } else {
                            char dead[MAX_PATH];
                            stale = 1;
                            wsprintfA(dead, "%s.%lu.lock", path, pid);
                            DeleteFileA(dead);
                        }
                    }
                } while (FindNextFileA(h, &fd));
                FindClose(h);
            }
        }

        if (stale) {
            char bad[MAX_PATH];
            lstrcpynA(bad, path, MAX_PATH);
            lstrcatA(bad, ".bad");
            if (MoveFileExA(path, bad, MOVEFILE_REPLACE_EXISTING)) {
                log_line("the previous launch did not exit cleanly; WindowsInfo.ini moved to "
                         ".bad and the client will rebuild it. A client killed while writing this "
                         "file leaves one that crashes every launch after -- see the 2026-08-04 "
                         "note. Window positions are lost; starting is worth more.");
                /* OUR OWN marker still has to exist before we leave, or this launch is the one
                 * nobody can tell died. The early return is about there being no file left to
                 * park into, not about skipping the bookkeeping. */
                mh = CreateFileA(marker, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                                 CREATE_ALWAYS, FILE_ATTRIBUTE_HIDDEN, NULL);
                if (mh != INVALID_HANDLE_VALUE)
                    CloseHandle(mh);
                return;                           /* nothing to park into; the client writes it */
            }
            log_line("previous launch ended badly but WindowsInfo.ini could not be moved (%lu); "
                     "delete it by hand if the client will not start", GetLastError());
        }

        mh = CreateFileA(marker, GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, NULL,
                         CREATE_ALWAYS, FILE_ATTRIBUTE_HIDDEN, NULL);
        if (mh != INVALID_HANDLE_VALUE)
            CloseHandle(mh);
    }

    /* AND THE CHEAP SYNTAX CHECK, which catches the other shape of the same accident: a write cut
     * off mid-token rather than at a line boundary. It would not have caught the file that started
     * all this -- that is what the marker above is for -- but a half-written line is free to spot
     * and there is no reason to hand one to the client.
     *
     * MOVED, NOT REPAIRED: the client rebuilds a correct file from the xdat defaults, where
     * anything we reconstructed would be a guess about the player's old layout. */
    if (!windowsinfo_is_sane(in, (int)got)) {
        char bad[MAX_PATH];

        lstrcpynA(bad, path, MAX_PATH);
        lstrcatA(bad, ".bad");
        if (MoveFileExA(path, bad, MOVEFILE_REPLACE_EXISTING)) {
            log_line("WindowsInfo.ini was malformed (%lu bytes) -- moved to WindowsInfo.ini.bad; "
                     "the client will rebuild it. This is what a client killed mid-write leaves "
                     "behind, and reading it crashes the next launch.", got);
        } else {
            log_line("WindowsInfo.ini is malformed (%lu bytes) and could not be moved aside (%lu); "
                     "delete it by hand if the client will not start", got, GetLastError());
        }
        return;
    }

    for (i = 0; i < (int)got;) {
        int start = i, len, body, blen;
        while (i < (int)got && in[i] != '\n')
            i++;
        if (i < (int)got)
            i++;                                  /* keep the newline with its line */
        len = i - start;

        /* The line without its terminator, for matching only. The bytes copied out are always
         * the originals, so CRLF or LF survives whichever this file uses. */
        blen = len;
        while (blen > 0 && (in[start + blen - 1] == '\n' || in[start + blen - 1] == '\r'))
            blen--;
        body = start;

        if (blen >= 2 && in[body] == '[' && in[body + blen - 1] == ']') {
            const char *name = in + body + 1;
            const int nlen = blen - 2;
            parked = is_parked(name, nlen);
            if (parked) {
                for (k = 0; k < sizeof(g_parked) / sizeof(g_parked[0]); k++) {
                    if ((int)lstrlenA(g_parked[k]) == nlen &&
                        CompareStringA(LOCALE_INVARIANT, 0, g_parked[k], nlen,
                                       name, nlen) == CSTR_EQUAL) {
                        seen[k] = 1;
                        break;
                    }
                }
            }
            if (o + len + 32 >= (int)sizeof(out))
                return;                           /* refuse to write a truncated layout */
            memcpy(out + o, in + start, len);
            o += len;
            if (parked)
                o += wsprintfA(out + o, "posX=-20000\r\nposY=-20000\r\n");
            continue;
        }

        /* Inside a parked section the saved coordinates are dropped -- ours were just written.
         * width and height are kept: the xdat already zeroed those and the client is content to
         * carry them, so there is nothing to correct. */
        if (parked && blen >= 5 &&
            (CompareStringA(LOCALE_INVARIANT, NORM_IGNORECASE, in + body, 5, "posX=", 5) == CSTR_EQUAL ||
             CompareStringA(LOCALE_INVARIANT, NORM_IGNORECASE, in + body, 5, "posY=", 5) == CSTR_EQUAL))
            continue;

        if (o + len >= (int)sizeof(out))
            return;
        memcpy(out + o, in + start, len);
        o += len;
    }

    /* A window the player has never opened has no section at all, and the xdat default would
     * carry it -- but only until the first time it is shown, after which the client writes
     * whatever position it chose. Naming it now costs four lines and removes that whole race. */
    for (k = 0; k < sizeof(g_parked) / sizeof(g_parked[0]); k++) {
        if (seen[k])
            continue;
        if (o + (int)lstrlenA(g_parked[k]) + 48 >= (int)sizeof(out))
            return;
        o += wsprintfA(out + o, "\r\n[%s]\r\nposX=-20000\r\nposY=-20000\r\n", g_parked[k]);
    }

    f = CreateFileA(path, GENERIC_WRITE, 0, NULL, TRUNCATE_EXISTING,
                    FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) {
        log_line("could not open WindowsInfo.ini for writing (%lu); the old HUD may reappear",
                 GetLastError());
        return;
    }
    if (!WriteFile(f, out, (DWORD)o, &wrote, NULL) || wrote != (DWORD)o)
        log_line("WindowsInfo.ini write was short (%lu of %d)", wrote, o);
    else
        log_line("parked %d retired HUD windows in WindowsInfo.ini (%lu -> %d bytes)",
                 (int)(sizeof(g_parked) / sizeof(g_parked[0])), got, o);
    CloseHandle(f);
}

/* The other half of the marker in park_old_windows: this runs when the client exits NORMALLY and
 * does not run when it is killed or faults, which is exactly the distinction that makes the marker
 * mean anything. Nothing else is done on detach -- the process is going away. */
static void clear_launch_marker(const char *exe_path)
{
    char path[MAX_PATH];
    int n;

    lstrcpynA(path, exe_path, MAX_PATH);
    for (n = lstrlenA(path); n > 0; n--) {
        if (path[n - 1] == '\\' || path[n - 1] == '/') {
            path[n] = '\0';
            break;
        }
    }
    if (n <= 0)
        return;
    /* OURS ONLY -- the name carries this process's id, so a second client running alongside keeps
     * its own and is not mistaken for a crash next time. */
    {
        char marker[MAX_PATH];
        lstrcatA(path, "WindowsInfo.ini");
        wsprintfA(marker, "%s.%lu.lock", path, GetCurrentProcessId());
        DeleteFileA(marker);
    }
}

BOOL APIENTRY DllMain(HMODULE self, DWORD reason, LPVOID reserved)
{
    char exe[MAX_PATH];

    (void)reserved;
    if (reason == DLL_PROCESS_DETACH) {
        if (GetModuleFileNameA(NULL, exe, MAX_PATH) != 0)
            clear_launch_marker(exe);
        return TRUE;
    }
    if (reason == DLL_PROCESS_ATTACH) {
        InitializeCriticalSection(&g_bridge_cs);   /* the bridge lock -- it was never initialised,
                                                    * so every bridge_lock() was a no-op */
        g_bridge_cs_ready = 1;
        g_self = self;
        DisableThreadLibraryCalls(self);
        if (GetModuleFileNameA(NULL, exe, MAX_PATH) == 0)
            lstrcpyA(exe, "<unknown>");
        log_line("proxy attached to %s", exe);

        park_old_windows(exe);
        install_crash_logger();
        read_overlay_switch();

        hook_client_imports("at load");
        log_line(real_Direct3DCreate9 ? "Direct3DCreate9 hooked in at least one module"
                                      : "Direct3DCreate9 not imported by anything loaded yet");

        /* Engine.dll is what talks to the game server, and it imports connect() by name, so
         * this is the same kind of IAT patch as the one above. If it misses, auto-pairing
         * simply never fires and the manual code still works -- nothing else depends on it. */
        {
            HMODULE engine = GetModuleHandleA("Engine.dll");
            if (engine) {
                real_connect = (PFN_connect)hook_iat(engine, "ws2_32.dll", "connect",
                                                     my_connect);
                /* Same import table, same technique. Engine.dll imports recv and send by name
                 * -- and NOT WSARecv/WSASend, which is what makes this cheap. */
                real_recv = (PFN_recv)hook_iat(engine, "ws2_32.dll", "recv", my_recv);
                real_send = (PFN_send)hook_iat(engine, "ws2_32.dll", "send", my_send);
                log_line(real_recv && real_send
                             ? "IAT hooks installed on Engine.dll recv()/send()"
                             : "recv/send hook FAILED - session keys will not be captured");
                log_line(real_connect ? "IAT hook installed on Engine.dll connect()"
                                      : "connect() hook FAILED - auto-pairing will not fire");
            } else {
                log_line("Engine.dll not loaded yet - auto-pairing will not fire");
            }
        }
    }
    return TRUE;
}
