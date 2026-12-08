/* Shared-memory frame handoff between the CEF host process and the in-client proxy DLL.
 *
 * Included by BOTH sides -- l2chill_cef.exe (writer) and dsetup.dll inside L2.exe (reader) --
 * so any change here must be made once and both rebuilt.
 *
 * Why a separate process at all: see section 4.1 of
 * docs/superpowers/plans/2026-07-31-route3-cef-client-ui.md. Short version -- L2.exe reserves a
 * 1 MiB main-thread stack where CEF needs 1.5 MiB and only the executable's entry point can fix
 * that, and libcef.dll is a 228 MB image against a ~2 GB address space that is already under
 * pressure. So CEF stays out of the game process and only pixels cross over.
 *
 * Synchronisation is a seqlock rather than a mutex. The reader is the client's D3D9 render
 * thread and must never block on a browser that is busy or wedged: it either gets a coherent
 * frame or keeps last frame. `seq` is odd while a write is in progress, even when the buffer is
 * settled; a reader samples seq, copies, samples again, and retries if the value moved.
 */
#ifndef SHAREFRAME_H
#define SHAREFRAME_H

/* 'L2CF' -- guards against mapping a section that is not ours. */
#define L2CHILL_FRAME_MAGIC   0x4632434CU
/* BUMP THIS WHENEVER THE STRUCT BELOW CHANGES SHAPE, and reinstall both binaries together.
 *
 * 2 added the input ring; 3 added the game session; 4 dropped the port and added session keys;
 * 5 added live vitals; 6 added page-to-client commands; 7 added display-only regions and the
 * target frame; 8 added the target's npc template id; 9 added class and experience;
 * 10 added the race and the capture-all flag; 11 added the buff list; 12 added the
 * character sheet; 13 added the skill list; 14 added a command argument; 15 added a
 * numeric argument alongside it; 16 added hotkeys; 17 added cast events; 18 added the
 * action bar's key scheme; 19 added the keyed row's bindings; 20 added the inventory;
 * 21 replaced the key scheme with a bind table; 22 added an item's remaining mana;
 * 23 added the page's keyboard request; 24 sized the section for the LARGEST surface
 * rather than the current one, so the browser can be resized without remapping it;
 * 25 added the pet and servitor: state, bag, and the PetStatusShow open trigger;
 * 26 added the clan: header, roster, skills and wars;
 * 27 added the party;
 * 28 added the quest journal;
 * 29 added macros;
 * 30 added moving items between the character's bag and the pet's;
 * 31 added the summon's own effects, out of PartySpelled;
 * 32 added macro creation -- a name and its skill ids;
 * 33 gave a macro line a type, so it can be an action or a typed command;
 * 34 added the dyes, out of HennaInfo;
 * 35 added the dirty rectangle, so a paint no longer copies the whole surface twice;
 * 36 added each party member's own effects and CP, out of the PartySpelled we were discarding;
 * 37 added chat -- the lines received, and the line the page wants to say;
 * 38 added the system messages, so the panel can show combat on screen;
 * 39 added the clan's member detail and its rank table -- title, grade, privileges, apprentice;
 * 40 added the pending ask, so invitations can be answered from the panel;
 * 41 added the clan crest, both directions -- the 16x16 DXT1 the game already uses;
 * 42 added the NPC dialog: the page the server sends, and the bypass it sends back.
 * 46 added the multisell: the exchange lists, which are the one shop shape where what you GIVE
 *    matters as much as what you get -- so both halves cross rather than just the result.
 * 45 added the NPC shop: BuyList and SellList, which the DLL has recognised since it needed to
 *    know a typing window was open and has never looked inside.
 * 44 added the radar: what the DLL already knew about the world, published so the page can draw
 *    it. The caches behind Next Target and Pick Up have held npcs, players and ground items
 *    since those were built -- nothing new is parsed, it simply stopped being private.
 * 43 added reading a RANK's privileges. Writing them was already here -- what was missing was
 *    the question, which is RequestPledgePower with action 1 and is answered by
 *    ManagePledgePower (0x30). Without it the panel could only show a rank whose privileges had
 *    arrived attached to a MEMBER, so a grade nobody held could be written and never read.
 *
 * Version 4 exists because 3 was reused across a layout change: game_port was removed while a
 * client with the old header was still installed, so the DLL wrote fields four bytes away from
 * where the host read them. Both sides reported success and the panel silently never paired.
 * The DLL now refuses a section whose version it does not recognise. */
#define L2CHILL_FRAME_VERSION 51U   /* 51: cast_seq is a seqlock (odd while cast_* change, +2 per
                                     *     cast); aggro entries may be CHASES (L2CHILL_AGGRO_CHASE);
                                     * 50: party members carry up to 24 effects (12 hid a 13th buff:
                                     *     the elder recast Mental Shield forever, 2026-09-21);
                                     * 49: notify locator (chat/sys ring offsets) for the farm brain;
                                     * 48: radar blips carry type_id (npc/item id) + a name */

/* A sentinel the Python farm-brain scans for to find the notify locator (below), which then hands
 * it the byte offsets of the chat[]/sys[] rings -- so it reads them without transcribing the whole
 * clan/party/quest span that sits before them. A distinctive value + the structural checks on the
 * offsets that follow make a false hit in the header astronomically unlikely. */
#define L2CHILL_NOTIFY_MAGIC  0x4E4F5459U
#define L2CHILL_FISH_MAGIC    0x48534946U   /* "FISH": fishing block locator (farm-brain fishing mode) */
#define L2CHILL_AGGRO_MAGIC   0x32524741U   /* "AGR2": aggro ring locator (who hits us / the summon, + skill) */
#define L2CHILL_HOTKEY_MAGIC  0x4B544F48U   /* "HOTK": hotkey block locator (keys the bot watches, presses, player input) */
#define L2CHILL_PARTY_MAGIC   0x59545250U   /* "PRTY": party block locator (party_seq / leader / count / members) */
#define L2CHILL_AGGRO_CHASE   0xFFFFFFFFU   /* aggro entry 'skill' for a CHASE (MoveToPawn at the target):
                                             * the mob is running at it -- not a hit */
#define L2CHILL_HOTKEY_MAX    4
#define L2CHILL_AGGRO_MAX     32

/* WHAT A KEY CAN BE BOUND TO. Slots 0..11 are the action bar's keyed row, in order, and
 * everything after them is a panel action -- so an action id below L2CHILL_ACT_SLOTS IS the
 * slot, with no table in between. */
#define L2CHILL_ACT_SLOTS   12U
#define L2CHILL_ACT_SHEET   12U
#define L2CHILL_ACT_SKILLS  13U
#define L2CHILL_ACT_INV     14U
#define L2CHILL_ACT_LAYOUT  15U
#define L2CHILL_ACT_SELF    16U         /* target self, by packet */
/* The main window. The DLL only forwards this one -- the page owns the window -- but the number
 * is written down here because the bind table is shared and an action the two sides disagree
 * about is a key that opens the wrong thing. Room existed already, so no binary changed for it. */
#define L2CHILL_ACT_PANEL   17U
/* The clan window. Like ACT_PANEL the DLL only forwards this one -- the page owns the window --
 * but the number is written down here because the bind table is shared between the two sides and
 * an action they disagree about is a key that opens the wrong thing. The room was already
 * reserved, so no binary layout changed for it. */
#define L2CHILL_ACT_CLAN    18U
/* The party window. This fills the table -- ACT_MAX is 20 and 19 is the last free index -- so
 * the next action added here has to raise ACT_MAX, which changes the bind array's size and so
 * changes the frame layout. Worth knowing before it is discovered by a panel that silently
 * stopped pairing. */
#define L2CHILL_ACT_PARTY   19U
#define L2CHILL_ACT_MAX     20U         /* room to add without moving anything */

/* Set on a bar_slot value to mean "this is an ITEM id, not a skill id". See bar_slot below.
 * panel.js carries the same number as BAR_ITEM; they have to agree. */
#define L2CHILL_BAR_ITEM    0x10000U

/* Set on a bar_slot value to mean "this is one of the DO_ codes below, not an id at all".
 *
 * Safe alongside BAR_ITEM because neither flag is reachable as a real id: Interlude item ids stop
 * well short of 65536 and skill ids stop around 5000. panel.js carries both numbers and they have
 * to agree with these.
 *
 * WHAT THIS IS FOR. Everything on the bar until now was a thing the player OWNS -- a skill or an
 * item -- and none of that lets them attack. The client's own bar has Attack, Pick Up, Next
 * Target and the rest on it, and a player using our bar instead had no way to swing a sword
 * except clicking the monster. */
#define L2CHILL_BAR_ACTION  0x20000U

/* Set on a bar_slot value to mean "this is a MACRO id". panel.js carries the same number as
 * BAR_MACRO.
 *
 * THE DLL DELIBERATELY CANNOT FIRE ONE, and that is the whole reason this bit exists rather
 * than the macro being stored as a skill. A macro is a LIST the client replays, one line at a
 * time with a pause between them -- the server has no "run macro" request, which is why the game
 * itself puts macros on a bar rather than running them from their window. The replay lives in
 * the page, so a keyed slot holding a macro must NOT be sent straight to the wire; the DLL
 * recognises the bit, declines, and lets the key fall through to the page exactly as an item it
 * cannot resolve already does.
 *
 * Without the bit that slot would have reached queue_use_skill with 0x40000|id as the skill id,
 * and the server would have been asked to cast skill 262,148. */
#define L2CHILL_BAR_MACRO   0x40000U

/* The actions the DLL knows how to send, and the packet each one becomes.
 *
 * DELIBERATELY NOT the server's own RequestActionUse ids. Three different packets are involved
 * -- 0x45 RequestActionUse, 0x0a AttackRequest, 0x37 RequestTargetCanceld, 0x1b
 * RequestSocialAction -- so a number here names an INTENTION and the DLL picks the wire format.
 * Passing 0x45's ids straight through would have made "attack" unrepresentable and tied the page
 * to a packet layout it has no business knowing.
 *
 * ASSIST IS THE ONLY ONE STILL MISSING, and only for monsters. Next Target and Pick Up were left
 * out of the first version too, on the argument that they are client-side and have no packet --
 * see the correction at DO_NEXT_TARGET below, which is the more useful thing to read. Assist is
 * different in kind: TargetSelected (0x29) is broadcast when a PLAYER changes target, so
 * assisting a player is computable, but nothing announces what a monster has decided to attack.
 * That one really does need the server. */
#define L2CHILL_DO_ATTACK      1U       /* 0x0a AttackRequest on the current target */
#define L2CHILL_DO_SIT         2U       /* 0x45 action 0  -- sit/stand */
#define L2CHILL_DO_RUN         3U       /* 0x45 action 1  -- walk/run */
#define L2CHILL_DO_MOUNT       4U       /* 0x45 action 38 -- mount/dismount */
#define L2CHILL_DO_UNTARGET    5U       /* 0x37 RequestTargetCanceld */
#define L2CHILL_DO_SELF        6U       /* 0x04 Action on our own object id */
#define L2CHILL_DO_PET_ATTACK  7U       /* 0x45 action 16 */
#define L2CHILL_DO_PET_STOP    8U       /* 0x45 action 17 */
#define L2CHILL_DO_PET_FOLLOW  9U       /* 0x45 action 15 -- a TOGGLE, follow <-> stay */
/* ONE BUTTON, TWO ACTION IDS, and getting this wrong is why unsummon did nothing for a year of
 * pets. RequestActionUse 52 is guarded by `pet instanceof L2SummonInstance` and 19 by
 * `pet instanceof L2PetInstance`: a servitor is dismissed by one, a wolf or hatchling by the
 * other, and each silently ignores the other's creature. We sent 52 always, so every real pet
 * refused without a word -- the server answers a guard it did not pass with nothing at all.
 *
 * The DLL picks from g_pet.summon rather than the page sending two codes: the page would have
 * to know which creature is out to choose, the DLL already does, and a button labelled
 * "Unsummon" means the same thing to the player either way. */
#define L2CHILL_DO_PET_UNSUMMON 10U     /* 0x45 action 19 for a pet, 52 for a servitor */
/* The pet fetches what is on the ground: RequestPetGetItem (0x8f), one D naming the item.
 *
 * NOT a RequestActionUse at all, which is why it was missing rather than merely unmapped -- the
 * server has no action id for it. The object id is chosen here exactly as L2CHILL_DO_PICKUP
 * chooses the character's, from the spawn and drop packets we already track. */
#define L2CHILL_DO_PET_PICKUP  13U      /* 0x8f RequestPetGetItem, nearest ground item */
/* Send the pet to whatever is targeted without attacking it: 0x45 action 53. Needs a target and
 * says so by refusing, as attack does. */
#define L2CHILL_DO_PET_GOTO    14U      /* 0x45 action 53 */
/* Chosen HERE and then sent as an ordinary Action, which is exactly what the game client does.
 *
 * These were left out of the first version on the reasoning that they are client-side and have
 * no packet. The first half is true, the conclusion was not: what is client-side is the CHOICE,
 * and the choice needs positions the server already sends us in NpcInfo, SpawnItem and DropItem.
 * We were receiving all three and throwing them away. */
#define L2CHILL_DO_NEXT_TARGET 11U      /* nearest live hostile that is not the target already */
#define L2CHILL_DO_PICKUP      12U      /* nearest item on the ground */
/* THE REST OF THE CLIENT'S ACTION TAB. Grouped by what each one needs, because that is what
 * decides whether we can send it at all:
 *
 *   20..44   nothing but constants
 *   45..47   the current target's OBJECT ID
 *   48..54   the current target's NAME, read out of CharInfo -- see target_player_name()
 *
 * The name group is the interesting one. Every packet in it identifies its subject with readS
 * and this server offers no object-id alternative, so for a while they looked unreachable. They
 * are not: the game plays by TARGETING somebody and pressing invite, so the name we need is
 * always the target's, and CharInfo has been telling us everyone's name all along. */
#define L2CHILL_DO_PARTY_LEAVE    20U   /* 0x2b */
#define L2CHILL_DO_PARTY_ACCEPT   21U   /* 0x2a, 1 */
#define L2CHILL_DO_PARTY_DECLINE  22U   /* 0x2a, 0 */
#define L2CHILL_DO_CLAN_LEAVE     23U   /* 0x26 */
#define L2CHILL_DO_CLAN_ACCEPT    24U   /* 0x25, 1 */
#define L2CHILL_DO_CLAN_DECLINE   25U   /* 0x25, 0 */
#define L2CHILL_DO_ALLY_LEAVE     26U   /* 0x84 */
#define L2CHILL_DO_ALLY_DISSOLVE  27U   /* 0x86 */
#define L2CHILL_DO_STORE_SELL     28U   /* 0x73 */
#define L2CHILL_DO_STORE_BUY      29U   /* 0x90 */
#define L2CHILL_DO_CRAFT_DWARF    30U   /* 0x45 action 37 */
#define L2CHILL_DO_CRAFT_COMMON   31U   /* 0x45 action 51 */
#define L2CHILL_DO_TRADE_ACCEPT   32U   /* 0x44, 1 */
#define L2CHILL_DO_TRADE_CONFIRM  33U   /* 0x17, 1 */
#define L2CHILL_DO_TRADE_CANCEL   34U   /* 0x17, 0 */
#define L2CHILL_DO_DUEL_SURRENDER 35U   /* 0xd0 sub 0x30 */
#define L2CHILL_DO_DUEL_ACCEPT    36U   /* 0xd0 sub 0x28 */
#define L2CHILL_DO_UNSTUCK        37U   /* 0xaa, user command 52 */
#define L2CHILL_DO_RESTART        38U   /* 0x46 */
#define L2CHILL_DO_LOGOUT         39U   /* 0x09 */
#define L2CHILL_DO_MINIMAP        40U   /* 0xcd */
#define L2CHILL_DO_QUESTS         41U   /* 0x63 */
#define L2CHILL_DO_FRIEND_ACCEPT  42U   /* 0x5f, 1 */
#define L2CHILL_DO_MOUNT_CMD      43U   /* 0xaa, user command 61 */
#define L2CHILL_DO_DISMOUNT_CMD   44U   /* 0xaa, user command 62 */
/* Both of these were registered with no handler behind them until macOS wrote one (368a4466),
 * so pressing disband in the client's own action window did nothing at all. Neither reads a
 * payload. Dissolve STARTS a clan dissolution rather than completing one -- the clan survives
 * until the scheduled removal and the leader takes a death's XP penalty immediately -- which is
 * why the page confirms before sending this one and nothing else. */
#define L2CHILL_DO_PARTY_DISBAND  55U   /* 0x2d */
#define L2CHILL_DO_CLAN_DISSOLVE  56U   /* 0x28 */
/* Windows the panel owns, which send no packet at all. They are bar actions rather than keybinds
 * because L2CHILL_ACT_MAX is full at 20 and raising it changes the bind array's size, and so the
 * frame layout, for the sake of a shortcut nobody asked for. */
#define L2CHILL_DO_WIN_EFFECTS    57U
#define L2CHILL_DO_WIN_MACROS     58U
/* THE OTHER HALF OF EVERY INVITATION. Accept existed for party, clan, trade and friend because
 * those were the ones a player might press unprompted; decline did not, because the client's own
 * dialog was still on screen to press it with. Once the panel owns the dialog it owns both
 * answers -- and a dialog that can only say yes is worse than no dialog at all. */
#define L2CHILL_DO_TRADE_DECLINE  59U   /* 0x44, 0 */
#define L2CHILL_DO_FRIEND_DECLINE 60U   /* 0x5f, 0 */
#define L2CHILL_DO_ALLY_ACCEPT    61U   /* 0x83, 1 */
#define L2CHILL_DO_ALLY_DECLINE   62U   /* 0x83, 0 */
#define L2CHILL_DO_TO_VILLAGE     63U   /* 0x6d RequestRestartPoint, D 0 = nearest village (dead only) */
#define L2CHILL_DO_ITEM_LIST      64U   /* 0x0f RequestItemList: the server re-sends the whole bag */

#define L2CHILL_DO_TRADE_ASK      45U   /* 0x15  D target obj */
#define L2CHILL_DO_CLAN_INVITE    46U   /* 0x24  D target obj, D pledgeType 0 */
#define L2CHILL_DO_ALLY_INVITE    47U   /* 0x82  D target obj */

#define L2CHILL_DO_PARTY_INVITE   48U   /* 0x29        S name, D itemDistribution */
#define L2CHILL_DO_PARTY_OUST     49U   /* 0x2c        S name */
#define L2CHILL_DO_PARTY_LEADER   50U   /* 0xd0 sub 4  S name */
#define L2CHILL_DO_CLAN_OUST      51U   /* 0x27        S name */
#define L2CHILL_DO_DUEL_ASK       52U   /* 0xd0 sub 39 S name, D partyDuel */
#define L2CHILL_DO_FRIEND_ADD     53U   /* 0x5e        S name */
#define L2CHILL_DO_FRIEND_DEL     54U   /* 0x61        S name */

/* Socials are a contiguous block so one range test covers them: SOCIAL + n is 0x1b's action n,
 * and the server accepts 2..13 and punishes anything else as an "internal Social Action". */
#define L2CHILL_DO_SOCIAL     64U       /* + the social id, 2..13 */
#define L2CHILL_DO_SOCIAL_MIN  2U
#define L2CHILL_DO_SOCIAL_MAX 13U

#define L2CHILL_MOD_ALT    1U
#define L2CHILL_MOD_CTRL   2U
#define L2CHILL_MOD_SHIFT  4U

/* One binding. Sixteen bits each so the struct has no padding to disagree about across the two
 * compilers that map this section. */
struct l2chill_bind {
    unsigned short vk;                  /* a Windows virtual key code; 0 means unbound */
    unsigned short mods;                /* L2CHILL_MOD_*, or 0 for a bare key */
};

/* The complete set of things the panel may ask the client to do. */
#define L2CHILL_CMD_NONE         0U
#define L2CHILL_CMD_TARGET_SELF  1U
#define L2CHILL_CMD_USE_SKILL    2U
#define L2CHILL_CMD_USE_ITEM     3U
/* Turn automatic soulshots/spiritshots on or off for one item id. The same packet the game's own
 * action bar sends when a shot is right-clicked: the state belongs to the SERVER, which is why
 * this is not "use this item repeatedly". cmd_num is the item id, cmd_arg is "1" or "0". */
#define L2CHILL_CMD_AUTO_SHOT    4U
/* Do one of the L2CHILL_DO_ codes: attack, sit, a social, a pet command. cmd_num carries the
 * code and there is no argument.
 *
 * The DLL fires an action bar slot itself on a key press and only reaches this when the page is
 * the one asking -- a slot CLICKED with the mouse -- which is the same split UseItem already
 * has. Note the asymmetry that split implies and which cost an evening once: a slot the DLL
 * fires never comes through here at all, so a bug fixed only in this path is a bug that survives
 * every keyboard press. */
#define L2CHILL_CMD_DO_ACTION    5U
/* Use or equip something in the PET's bag: RequestPetUseItem (0x8a), one object id in cmd_num.
 *
 * A command rather than a DO_ code because it carries an argument, and the same packet whether
 * the item is armour, a weapon or food -- the server decides which from the item, exactly as
 * UseItem does for the character. A wolf wearing armour and a wolf eating are one action here. */
#define L2CHILL_CMD_PET_USE      6U
/* Make the pet or servitor use one of ITS skills: RequestActionUse (0x45) with cmd_num as the
 * action id -- 1007 for Blessing of Queen, 45 for Master Recharge, and so on.
 *
 * A raw action id and not a DO_ code, which is the opposite of the rule everywhere else in this
 * file, and deliberately. The DO_ codes exist because a bar slot names an INTENTION and the DLL
 * picks the packet; here there is exactly one packet, the id IS the vocabulary, and there are
 * fifty of them that differ per summon. Wrapping each in a code of our own would be a second
 * numbering to keep in step with the server's for no gain. Bounded below rather than enumerated. */
#define L2CHILL_CMD_PET_SKILL    7U
/* Ask for the clan roster and the war list again. Two packets, not one, and the war list is the
 * reason this exists at all: the roster arrives unprompted at login and stays current through the
 * add/update/delete packets, but NOTHING sends a war list unless it is asked for. A Wars tab that
 * never asked shows an empty list, which reads as peace. */
#define L2CHILL_CMD_CLAN_REFRESH 8U
/* Abandon a quest: RequestQuestAbort (0x64), the quest id in cmd_num. */
#define L2CHILL_CMD_QUEST_ABORT  9U
/* Delete a macro: RequestDeleteMacro (0xc2), the macro id in cmd_num. Running one is NOT a
 * command -- see the note in the page. */
#define L2CHILL_CMD_MACRO_DEL   10U
/* Move one item between the character's bag and the PET's: RequestGiveItemToPet (0x8b) one way
 * and RequestGetItemFromPet (0x8c) the other. cmd_num is the item's OBJECT id -- the handle that
 * tells one of two identical swords apart -- and cmd_arg carries the count as decimal text.
 *
 * TWO COMMANDS AND NOT ONE WITH A DIRECTION FLAG, because they are two packets with different
 * shapes: give reads two D and take reads three, the third a zero the server ignores. A single
 * command would have to carry the direction anyway and would then decide the packet from it,
 * which is the same switch one level further from the thing it describes.
 *
 * THE COUNT IS THE POINT of these carrying an argument at all. The bag holds stacks, the pet's
 * armour and its food are both moved by this one gesture, and "the whole stack" is right for
 * food and catastrophic for adena. So the page asks whenever the stack is larger than one and
 * sends what the player answered; the server bounds it again against what they really hold. */
#define L2CHILL_CMD_PET_GIVE    11U
#define L2CHILL_CMD_PET_TAKE    12U
/* Put an item on the ground: RequestDropItem (0x12), cmd_num the object id and cmd_arg the count
 * as decimal text -- the same shape the pet transfers use, and for the same reason.
 *
 * THE PACKET CARRIES A POSITION and the DLL supplies it, not the page. The server drops the item
 * where the packet says and validates the distance from the character, so the only correct answer
 * is where the character is standing -- which the page does not know and the DLL already tracks
 * for the pick-up and radar code. A page-supplied coordinate would be a page that can throw items
 * across the map, which is the sort of thing that gets a server rolled back. */
#define L2CHILL_CMD_DROP_ITEM   13U
/* Create a macro: RequestMakeMacro (0xc1). Its argument does not fit in cmd_arg -- a name plus a
 * dozen skill ids is far past 48 bytes -- so it travels in its own block below, and cmd_num and
 * cmd_arg are unused for this one. See macro_make_name. */
#define L2CHILL_CMD_MACRO_MAKE  14U
/* TYPE ONE OF THE SERVER'S OWN COMMANDS. cmd_arg carries the line -- ".tp", ".sellbuffs" and the
 * rest -- and the DLL types it into the chat line exactly as a player would.
 *
 * THIS IS THE WIDEST THING ON THIS CHANNEL and is bounded accordingly. It must begin with '.' or
 * '/', which is what makes it a COMMAND rather than a sentence said in whatever channel the
 * player last used; the rest is the same set do_use_skill accepts, with no way to express a
 * newline, a second command, or a whisper to somebody else. The page filters it, the host
 * filters it, the DLL filters it again.
 *
 * The page still cannot invent one usefully: a command the server does not implement is typed
 * and answered with "incorrect command", which is what typing it by hand does too. */
#define L2CHILL_CMD_SAY         15U
/* PRESS A KEY THE CLIENT'S OWN UI LISTENS FOR. cmd_num is a Windows virtual key code and cmd_arg
 * carries the modifiers as letters -- "a" alt, "c" ctrl, "s" shift, "" for none.
 *
 * WHY THIS EXISTS AT ALL, given the whole point of this channel is that the page picks verbs
 * rather than describing them: some of the client's windows have no packet and never will. The
 * Options dialog is entirely client-side -- resolution, gamma, volumes -- so nothing crosses the
 * network when it opens, and once our HUD replaces the interface there is no button left to
 * click. A synthesised key is the only route to it.
 *
 * Bounded to what a UI key can be: a function key, a letter or a digit, with modifiers. It
 * cannot type text, cannot press Enter, and cannot hold a key down -- so it can open a window
 * and cannot play the game. The page still chooses from a list it does not invent. */
#define L2CHILL_CMD_SEND_KEY    16U
/* THE CLAN COMMANDS THAT NAME SOMEBODY. cmd_num is the verb below and cmd_arg carries the name,
 * or "name|extra" for the two that take a second field.
 *
 * One command with a verb rather than four commands, and that is the opposite of the choice made
 * for the pet transfers -- worth saying why. Those were two genuinely different PACKET SHAPES
 * and the direction decided which. These four are the same shape: an opcode and one or two
 * strings, differing only in which opcode and whether a number follows. The switch would have
 * been the same size either way, so it sits next to the thing it describes.
 *
 * Every one of them acts on a NAME, which is why they could not use the existing name_packet
 * helper: that one takes the name from the current TARGET, and a clan roster is a list of people
 * who are mostly not standing in front of you. */
/* 18 WAS A SYNTHESISED CLICK AND IS DELIBERATELY GONE.
 *
 * It existed for exactly one thing: reaching the Options dialog, which has no key and no packet
 * and lives as a button inside the system menu. interface.xdat now leaves that button alone in
 * the bottom-right corner where it stays put, so the player clicks it themselves and nothing
 * needs to click for them.
 *
 * Removed rather than kept for later, because a click can do anything a mouse can -- it is the
 * widest thing this channel ever carried, it was argued for on the strength of one button that
 * had no other route, and that argument no longer holds. Re-adding it is a revert away and would
 * need its own reason. The number is left unused rather than recycled so an older panel talking
 * to a newer DLL cannot mean something by it. */
#define L2CHILL_CMD_PLEDGE      17U
#define L2CHILL_PLEDGE_WAR_START 1U     /* 0x4d  S clan name */
#define L2CHILL_PLEDGE_WAR_STOP  2U     /* 0x4f  S clan name */
#define L2CHILL_PLEDGE_TITLE     3U     /* 0x55  S member, S title */
#define L2CHILL_PLEDGE_GRADE     4U     /* 0xd0 sub 0x1c  S member, D grade */
/* THE THREE THAT ASK RATHER THAN CHANGE, which is why they sit here despite sending no name in
 * one case: they are the same family, the same opcode, and the page reaches them the same way.
 *
 * The clan window has said "not sent with the roster" against a member's title and rank since it
 * was built, and that was true -- PledgeShowMemberListAll carries neither. It is NOT true that
 * they are unreachable: the game's own Member Info panel asks for them per member and gets them
 * back, which is what these do.
 *
 * ASKED PER MEMBER, ON SELECTION, rather than for the whole roster at once. There is no bulk
 * form -- the server answers one member per request -- and eighty requests to fill a list nobody
 * is reading is a burst of traffic to draw text that only matters for the row being looked at. */
#define L2CHILL_PLEDGE_MEMBERINFO 5U    /* 0xd0 sub 0x1d  D 0, S member -> 0xfe 0x3d */
#define L2CHILL_PLEDGE_POWERINFO  6U    /* 0xd0 sub 0x1b  D 0, S member -> 0xfe 0x3c */
#define L2CHILL_PLEDGE_GRADES     7U    /* 0xd0 sub 0x1a  nothing      -> 0xfe 0x3b */
/* Remove somebody from the clan BY NAME. RequestOustPledgeMember (0x27) takes a writeS, and the
 * existing L2CHILL_DO_CLAN_OUST reaches it through name_packet -- which reads the current TARGET.
 * A clan roster is a list of people who are mostly not standing in front of you, and the window
 * has been telling players to go and target somebody first ever since. Same fix the party window
 * got: the name comes from the roster the server sent us. */
#define L2CHILL_PLEDGE_OUST       8U    /* 0x27           S member */
/* SET WHAT A RANK MAY DO: RequestPledgePower (0xc0), D rank, D action 2, D privileges.
 *
 * PRIVILEGES BELONG TO A RANK, NOT TO A PERSON, and that is the one thing about this the panel
 * has to say out loud. The window reaches it through a member -- because that is how anybody
 * thinks about it, "what can this person do" -- but the packet takes a grade, and saving it
 * changes what EVERY member of that grade may do. A UI that hid this would be a leader quietly
 * promoting nine people while editing one.
 *
 * cmd_arg carries "rank|privileges", both decimal, which is the same two-field shape the title
 * and grade verbs already use. The server refuses this for anybody who is not the clan leader,
 * and silently strips almost everything for grade 9 -- academy members are allowed the warehouse
 * and the two door rights and nothing else. Neither rule is duplicated here; both are the
 * server's and it applies them whatever we send. */
#define L2CHILL_PLEDGE_PRIVS      9U    /* 0xc0           D rank, D 2, D privs */
/* ASK WHAT A RANK MAY DO: RequestPledgePower (0xc0) again, D rank, D 1, and no third field --
 * the server reads the privileges word only when the action is 2.
 *
 * THE REPLY DOES NOT SAY WHICH RANK IT IS ABOUT. ManagePledgePower writes an opcode, two zeros
 * and the mask, and that is the whole packet -- so the rank has to be remembered on this side
 * between the question and the answer. The DLL keeps the one it last asked for and publishes it
 * beside the mask, which lets the page throw away an answer to a question it has moved on from
 * rather than draw it under the wrong rank.
 *
 * cmd_arg carries the rank alone, decimal. */
#define L2CHILL_PLEDGE_RANKPRIVS 10U    /* 0xc0           D rank, D 1  -> 0x30 */

/* TARGET SOMEBODY IN THE PARTY: RequestAction (0x04) on their object id, which is the packet a
 * mouse click on them sends and the one L2CHILL_DO_SELF and DO_NEXT_TARGET already build. cmd_num
 * carries the id.
 *
 * The party window could show a healer everything about a member and give them no way to ACT on
 * one, and targeting is the half that matters: a heal, a resurrection, a cleanse are all aimed at
 * the current target, and the panel can already cast every one of them. Without this the window
 * was a thing to read while reaching for the mouse.
 *
 * BOUNDED TO THE ROSTER, checked in the DLL against the list the server sent us. Nothing about the
 * packet requires that -- an object id is an object id, and the client happily targets across the
 * map -- which is exactly why the bound is written down rather than assumed. Without it a page
 * that had been edited could click anything the client knows about, at any range, with no mouse.
 * At most eight people who chose to stand next to the player is a blast radius worth having.
 *
 * NOT FOLDED INTO THE PARTY COMMAND BELOW, though both act on a party member from the same row.
 * That one identifies its subject with a writeS and this one with a D: two packet shapes, two
 * commands, the same split the pet transfers were kept apart for. */
#define L2CHILL_CMD_TARGET_OBJ  19U
/* ACT ON A PARTY MEMBER -- remove them from the party, or hand them the party. cmd_num is the verb
 * below and cmd_arg carries their OBJECT ID as decimal text.
 *
 * Both were reachable before and only against the current TARGET, because the packets name a
 * player and name_packet reads target_player_name(). That is the wrong subject for a roster: the
 * member a leader wants gone is frequently the one who has run off, and targeting them first is a
 * step the client's own party window does not ask for either.
 *
 * ONE COMMAND WITH A VERB, on the same reasoning the clan commands are grouped: 0x2c and 0xd0
 * sub 4 are one opcode and one writeS apart, so the switch is the same size either way and sits
 * next to the thing it describes.
 *
 * THE SUBJECT TRAVELS AS AN ID AND NOT AS A NAME, which is the one place this departs from the
 * clan commands, and the departure is the point. The DLL holds the roster the server sent it, so
 * it can turn an id into a name that the SERVER chose; a name crossing this channel is a name the
 * PAGE chose, and an oust packet naming whoever a modified page liked is a strictly worse thing to
 * be able to build. The clan commands carry text because two of them declare war on a clan that
 * appears in no roster and had to be typed -- there was no id to send. Here there always is one.
 *
 * An id belonging to nobody on the roster is refused rather than sent, exactly as name_packet
 * refuses when nothing suitable is targeted, and for the same reason: the alternative is a packet
 * naming the empty string and a system message about the wrong thing entirely. */
#define L2CHILL_CMD_PARTY       20U
#define L2CHILL_PARTY_OUST_V     1U     /* 0x2c        S name */
#define L2CHILL_PARTY_LEADER_V   2U     /* 0xd0 sub 4  S name */
/* ASSIST: take a party member's target. cmd_num is the MEMBER's object id, and the DLL sends an
 * Action on whatever that member was last seen selecting.
 *
 * The gesture the client already has -- PartyWnd.uc's OnRButtonUp calls a native RequestAssist
 * with the row's id -- and no packet of its own. The client can only know another player's target
 * from TargetSelected (0x29), which the server broadcasts to everyone in range; the DLL keeps the
 * last one per member and this resolves it. Nothing about that state reaches the panel, which is
 * why assist costs no frame version: the page names a MEMBER, never a target.
 *
 * Its own command rather than a third L2CHILL_CMD_PARTY verb, because the subject is different in
 * kind. Those two act ON the member named; this one acts on somebody else entirely and merely
 * reads the member to find them. Sharing a verb space would have made "the id in cmd_arg" mean
 * two different things depending on the number beside it. */
#define L2CHILL_CMD_ASSIST      21U
/* SAY SOMETHING: Say2 (0x38), reading say_type, say_text and say_to from the frame.
 *
 * NOT L2CHILL_CMD_SAY, which types into the game's chat line as a player would and is kept for
 * exactly what it was built for -- the server's own dot-commands. Chat is a PACKET and always
 * was; typing it would mean synthesising a hundred keystrokes per sentence, losing anything the
 * client's own line does not accept, and racing the player's real typing.
 *
 * THE BOUND HERE IS DIFFERENT IN KIND from every other string on this channel, and it is worth
 * being honest about why. Everywhere else the panel picks a verb the client already implements
 * and the text is a name from a list. This is a player writing a sentence, so the content cannot
 * be whitelisted without breaking the feature -- what IS bounded is the shape: one line, no
 * control characters, a length the server itself enforces, and a channel from the fixed set
 * above. A page cannot use it to do anything a player could not do by typing. */
#define L2CHILL_CMD_SAY2        22U
/* SET THE CLAN'S CREST: RequestSetPledgeCrest (0x53), reading set_crest and set_crest_len.
 *
 * The panel draws it. There is no file picker here and there does not need to be one -- a crest is
 * sixteen pixels square, which is a thing to draw rather than a thing to import, and asking the
 * DLL to read an arbitrary file off disk for the page would be a far wider door than this feature
 * is worth. The page paints, encodes DXT1, and sends the same 256 bytes the client would have.
 *
 * The server checks clan level 3 and the REGISTER_CREST privilege and answers with a system
 * message either way, so neither is checked here. */
#define L2CHILL_CMD_CREST_SET   23U
/* ASK FOR A CREST BY ID: RequestPledgeCrest (0x68), cmd_num the crest id. The clan header carries
 * the id and never the image, so without this the window knows a crest exists and cannot draw it. */
#define L2CHILL_CMD_CREST_GET   24U
/* DESTROY an item, and CRYSTALLIZE one. RequestDestroyItem (0x59) and RequestCrystallizeItem
 * (0x72), both D object id, D count -- the same shape as the drop, which is why they sit beside
 * it and share the panel's one confirm strip.
 *
 * SEPARATE COMMANDS RATHER THAN A VERB, on the rule this file already follows for the pet
 * transfers: the packets differ, and a verb would decide the packet one level further from the
 * thing it names. They differ from the drop in the one way that matters -- an item on the ground
 * can be picked back up, and these two are gone.
 *
 * NEITHER CONDITION IS CHECKED HERE. Crystallizing needs the Crystallize skill and an item with a
 * crystal count; the server tests both and answers with a system message, and a copy of those
 * rules on this side would be a second opinion that goes stale the first time an item's data
 * changes. The panel offers the button and the server decides. */
#define L2CHILL_CMD_DESTROY_ITEM 25U    /* 0x59  D obj, D count */
#define L2CHILL_CMD_CRYSTALLIZE  26U    /* 0x72  D obj, D count */
/* ANSWER THE SERVER'S GENERIC DIALOG: DlgAnswer (0xc5), D messageId, D answer, D requestId.
 * cmd_num is the message id; cmd_arg carries "answer|requestId". */
#define L2CHILL_CMD_DLG_ANSWER   27U
/* FOLLOW A LINK IN AN NPC PAGE: RequestBypassToServer (0x21), one writeS, read from the bypass
 * block above.
 *
 * THE WIDEST THING THE PAGE CAN SEND, and the one place where "the page picks a verb it does not
 * invent" is literally true rather than a design rule: the string was minted by the server, in
 * this session, for this player, and handed to us inside the page it wants back. We do not parse
 * it, filter it or understand it -- filtering would corrupt a token, and the server refuses any
 * bypass it did not issue. The bound is the length. */
#define L2CHILL_CMD_BYPASS       28U

/* BUY FROM AN NPC and SELL TO ONE. RequestBuyItem (0x1f) is D listId, D count, then D itemId and
 * D quantity per line; RequestSellItem (0x1e) is D listId, D count, then D objectId, D itemId and
 * D quantity.
 *
 * ONE LINE PER COMMAND. The packets can carry a basket and the panel does not offer one: a shop
 * where every click is its own transaction cannot half-fail, and the server answers each with a
 * fresh list either way.
 *
 * THE SELL SIDE DOES NOT CARRY THE ITEM ID, though the packet wants one -- the DLL looks it up in
 * the inventory it already tracks, by the object id it was given. A page that sent both could
 * send a pair that do not belong together; this way there is only one thing to be wrong about,
 * and it is checked against what the server told us we are carrying.
 *
 * cmd_num is the id -- the item id to buy, the object id to sell -- and cmd_arg is
 * "listId|quantity". */
#define L2CHILL_CMD_SHOP_BUY     29U    /* 0x1f  D list, D 1, D itemId, D count */
#define L2CHILL_CMD_SHOP_SELL    30U    /* 0x1e  D list, D 1, D obj, D itemId, D count */

/* TAKE ONE LINE OF AN EXCHANGE: MultiSellChoose (0xa7), D listId, D entryId, D amount.
 *
 * THE ENTRY ID GOES BACK EXACTLY AS IT ARRIVED. The server divides it by 100000 to recover the
 * entry and takes the remainder as the enchant level, so it is a compound number rather than an
 * index -- anything "helpful" done to it here, like renumbering from zero, would ask for a
 * different trade than the one the player pressed.
 *
 * cmd_num is the entry id, cmd_arg is "listId|amount". */
#define L2CHILL_CMD_MSELL_PICK   31U    /* 0xa7  D list, D entry, D amount */
#define L2CHILL_CMD_MOVE         32U    /* 0x01  MoveBackwardToLocation; cmd_arg = "x,y" decimal */
#define L2CHILL_CMD_CHAR_START   33U    /* press Enter (= Start) on the character-select screen after a
                                         * RequestRestart, so a scheduled break can re-enter the world.
                                         * SEND_KEY refuses Enter on purpose; this one is the single,
                                         * named exception and brings the game window forward first. */

/* The first command that carries an ARGUMENT, and the first widening of this vocabulary since
 * it was written. Worth being explicit about what changed and what did not.
 *
 * What did not: the page still cannot describe an action. It picks a verb the client already
 * implements, exactly as before.
 *
 * What did: one verb now takes a string, and that string is TYPED INTO THE GAME'S CHAT LINE.
 * So it is validated at both ends -- letters, digits, space, apostrophe, hyphen and full stop
 * only, and never leading with any of the punctuation. A skill name cannot contain a newline,
 * cannot begin with '/', and cannot be long enough to overrun the line. Without that a page
 * the player had edited could type anything it liked into the game as them.
 *
 * The bound is the client's chat line rather than this buffer: 48 is far more than any skill
 * name in the game and comfortably less than the line's own limit. */
#define L2CHILL_CMD_ARG_MAX 48

/* Session-local so two clients on one machine do not collide; the host appends a pid. */
#define L2CHILL_FRAME_PREFIX  "Local\\l2chill_cef_frame_"

/* Upper bound on the surface we are willing to map, so a bad header cannot make us
 * allocate wildly. 1920x1080 BGRA is 8.3 MB; allow a little headroom. */
#define L2CHILL_FRAME_MAX_W   2560
#define L2CHILL_FRAME_MAX_H   1440

/* Input travels the other way: client -> browser. Because CEF lives in another process, the
 * WndProc hook cannot call SendMouseMoveEvent directly; it queues events here and the host
 * drains them on its UI thread.
 *
 * Single producer (the client's window thread), single consumer (the host), so a plain ring
 * with one index owned by each side needs no lock. The client owns `in_head`, the host owns
 * `in_tail`. A full ring drops the oldest rather than blocking the game's message pump. */
#define L2CHILL_INPUT_CAP 256

/* DISPLAY-ONLY REGIONS -- the parts of the page that are painted but must NOT take the click.
 *
 * Click ownership is decided by pixel alpha, which is exactly right for a window the player
 * drags: paint something and it is yours. It is exactly WRONG for a target frame, a buff bar or
 * a radar, because those are read rather than pressed and they sit over the middle of the
 * screen, where every click is meant for the game. Without this the first target frame we drew
 * would have made a band across the screen unclickable.
 *
 * So the page declares which of its rectangles are for looking at. Alpha still decides first --
 * a transparent pixel is never ours -- and a hit inside one of these rectangles is then handed
 * back to the game. The page stays the authority on its own layout, which is the property that
 * has kept the DLL from needing to know where anything is.
 *
 * Small and fixed: a handful of read-only panels is the whole use case, and a bound means
 * panel_hit() is a short loop with no allocation on the client's window thread. */
#define L2CHILL_PASSTHRU_MAX 24

struct l2chill_rect {
    int x, y, w, h;            /* page pixels, same space as the input events */
};

/* THE BUFF LIST, from MagicEffectIcons (0x7f).
 *
 * The whole list arrives in every packet -- the server sends no deltas -- so this is a snapshot,
 * and replacing it wholesale is the correct handling rather than a shortcut.
 *
 * 40 is well above what the client can show at once and keeps this a fixed block; a server that
 * somehow sent more would have the tail dropped rather than anything overrun. */
#define L2CHILL_BUFF_MAX 40

/* THE SKILL LIST, from SkillList (0x58). Sent whole on entering the world and again whenever
 * the set changes, so like the buffs this is a snapshot to be replaced rather than merged.
 *
 * 160 is comfortably above a max-level character with every subclass skill learned. */
#define L2CHILL_SKILL_MAX 160

/* THE INVENTORY, from ItemList (0x1b) and kept current by InventoryUpdate (0x27).
 *
 * 120 is above a full Interlude inventory with the weight limit raised. Beyond it the tail is
 * dropped rather than anything overrun, and the panel says how many it is not showing rather
 * than quietly ending the list.
 *
 * The item's NAME is not here and never will be: it is 9,165 entries out of the player's own
 * itemname-e.dat and belongs in the page, exactly like skill names and monster names. What
 * crosses is what the packet said. */
#define L2CHILL_ITEM_MAX 120

/* The pet's bag. Twelve slots in the retail client and NO PACKET SAYS SO -- the limit is
 * hardcoded client-side and nothing in PetItemList carries it -- so this is a bound on what we
 * will store rather than a claim about what the pet can hold. Generous on purpose. */
#define L2CHILL_PET_ITEM_MAX 24

/* What the summon is buffed with. Smaller than the player's 40 on purpose rather than by
 * oversight: PartySpelled excludes toggles and the three Cubic ids outright, and nobody stacks a
 * full buff bar onto a wolf. Overflow is dropped with a count that still says how many arrived,
 * which is the same stance the roster takes. */
#define L2CHILL_PET_EFFECT_MAX 24

/* Lines in a macro the PANEL can build. The client's own limit is higher, and the server bounds
 * the whole thing by the total command length rather than the count -- twelve skill lines is
 * comfortably inside that and is already more than any macro anybody writes. */
#define L2CHILL_MACRO_MAKE_MAX 12

/* ONE LINE OF A MACRO BEING BUILT.
 *
 * type is the packet's own: 1 a skill, 3 an action, 4 a typed command. d1 carries the skill or
 * action id and is 0 for a typed one; text carries the command and is empty for the other two.
 *
 * THE TYPED LINE IS THE ONE THAT NEEDED ARGUING ABOUT, and it is here because a macro without
 * "/wait 30" is not worth building. It is the only place in this whole channel where the page
 * supplies TEXT that reaches the game as the player, so it is the only place bounded three
 * times: the page filters it, the host filters it again into this field, and the DLL checks it
 * once more before it goes near a packet. The set is the one do_use_skill already enforces --
 * letters, digits, space, apostrophe, hyphen, full stop and the leading slash -- so a line
 * cannot carry a newline, cannot start a second command, and cannot be long enough to overrun
 * the chat line it is typed into. */
struct l2chill_macro_line {
    int type;
    unsigned int d1;
    char text[36];
};

/* THE CLAN. Sized for what a clan actually is rather than for the maximum the server allows:
 * the roster cap here is a display bound, and a clan larger than it shows the first 80 with the
 * footer saying so, which beats refusing to draw. */
#define L2CHILL_CLAN_MEMBER_MAX 80
#define L2CHILL_CLAN_SKILL_MAX  32
#define L2CHILL_CLAN_WAR_MAX    16

/* Nine, which is the game's own cap. The list we receive never includes the player, so eight
 * is the most that can ever arrive -- the ninth slot is slack rather than need. */
#define L2CHILL_PARTY_MAX 9

/* CHAT, from CreatureSay (0x4a) and back out through Say2 (0x38).
 *
 * THE ONE PLACE IN THIS FRAME THAT IS NOT ASCII, and it is the reason the text fields here are
 * UTF-8 where every other string in this file is plain bytes. rd_utf16 keeps 0x20..0x7E and drops
 * the rest, which is invisible for an item name and unacceptable for chat on a server whose
 * players type Polish: half a sentence with the accented letters silently missing reads as a typo
 * by the person who sent it. So chat text is transcoded rather than filtered, and the host escapes
 * it back into the page as \u sequences.
 *
 * A RING, not a list. Chat never stops arriving and nothing about a line matters once it has
 * scrolled away, so the last 96 are kept and the count of everything ever received says where the
 * reader has got to -- a page that missed some knows it missed them rather than silently
 * renumbering. 96 is comfortably more than a window shows and cheap at this size.
 *
 * 160 UTF-8 bytes holds the game's own 100-character limit for anything Latin, and truncates
 * rather than overruns for text that is entirely accented. */
#define L2CHILL_CHAT_MAX      96
#define L2CHILL_CHAT_TEXT    160
#define L2CHILL_CHAT_NAME     36

/* Say2's channels, which are the server's own numbering and travel unchanged. Only the ones a
 * player can SEND are named here; the rest arrive, are shown, and need no constant. */
#define L2CHILL_CHAT_ALL        0
#define L2CHILL_CHAT_SHOUT      1
#define L2CHILL_CHAT_TELL       2
#define L2CHILL_CHAT_PARTY      3
#define L2CHILL_CHAT_CLAN       4
#define L2CHILL_CHAT_TRADE      8
#define L2CHILL_CHAT_ALLIANCE   9
#define L2CHILL_CHAT_HERO      17

/* THE CLAN CREST, and its size is not a guess: every Crest_*.bmp shipped with this server is
 * exactly 256 bytes beginning "DDS ", and the header parses as 16x16, DXT1, no mipmaps -- 128
 * bytes of header and sixteen 4x4 blocks of eight bytes each. The server's own CrestCache
 * declares PLEDGE at 256 and RequestSetPledgeCrest refuses anything longer.
 *
 * CARRIED AS THE FILE, not as pixels. The page decodes DXT1 to draw it and encodes DXT1 to set
 * it, which keeps the DLL free of any opinion about images -- it moves 256 bytes in each
 * direction and never looks inside them. */
#define L2CHILL_CREST_BYTES 256

/* How many things the radar carries. See the note on the block itself: the cap is about what can
 * be READ on a small round window, not about what the DLL knows. */
#define L2CHILL_RADAR_MAX 64

/* THE NPC SHOP. One list at a time, because the game only ever has one open.
 *
 * 96 because a grocer's buy list runs to about sixty and a full sell list is the player's whole
 * bag, which is already bounded at 120 -- the tail is dropped with a count that says so, the
 * same stance the inventory takes. */
#define L2CHILL_SHOP_MAX 96

/* THE MULTISELL, which is the exchange window: a list of trades, each giving some items for
 * others. Not the same thing as a shop and not worth pretending it is -- what you HAND OVER is
 * the part a player gets wrong, and a window that showed only the result would be the same
 * mistake the client's own makes.
 *
 * FOUR PARTS EACH SIDE. Almost every real entry is one product for one to three ingredients; the
 * few that are longer are reported with their true count so the page can say a line is not fully
 * shown rather than quietly offering a trade that costs more than it lists.
 *
 * 64 ENTRIES, and the server pages at 40 -- so a page always fits and the cap is only reached if
 * a build ever raises that. */
#define L2CHILL_MSELL_MAX   64
#define L2CHILL_MSELL_PARTS  4
#define L2CHILL_SHOP_NONE 0
#define L2CHILL_SHOP_BUY  1             /* BuyList (0x11): what the npc will sell us */
#define L2CHILL_SHOP_SELL 2             /* SellList (0x10): what it will take off us */

/* THE NPC DIALOG, from NpcHtmlMessage (0x0f) and back through RequestBypassToServer (0x21).
 *
 * CARRIED AS THE SERVER'S OWN MARKUP, not as extracted choices. The owner intends to serve custom
 * pages, and flattening them into a list of buttons would throw away exactly the part they are
 * writing. So the page renders it.
 *
 * 16 KB because these are files on the server and grow: a shop page with fifty rows, a quest with
 * a wall of text. The client's own limit is smaller, so anything that fits there fits here, and a
 * page longer than this is truncated with the length reported rather than dropped.
 *
 * THE BYPASS GOES BACK VERBATIM. The server calls encodeBypasses() before sending, which rewrites
 * every link into a token it will only accept once -- so the string is opaque, must not be
 * normalised, trimmed or rebuilt, and belongs in its own field rather than in cmd_arg's 48
 * bytes. */
#define L2CHILL_HTML_MAX    16384
#define L2CHILL_BYPASS_MAX    256

/* What the game is waiting to be told. See ask_kind in the frame. */
#define L2CHILL_ASK_NONE    0
#define L2CHILL_ASK_PARTY   1           /* AskJoinParty  (0x39) S name, D loot */
#define L2CHILL_ASK_CLAN    2           /* AskJoinPledge (0x32) D obj, S pledge */
#define L2CHILL_ASK_ALLY    3           /* AskJoinAlly   (0xa8) D obj, S name */
#define L2CHILL_ASK_FRIEND  4           /* AskJoinFriend (0x7d) S name, D 0 */
#define L2CHILL_ASK_TRADE   5           /* SendTradeRequest (0x5e) D obj -- no name in it */
/* THE SERVER'S GENERIC YES/NO: ConfirmDlg (0xed), answered with DlgAnswer (0xc5).
 *
 * This is the one the client shows in its DialogBox window, and it carries far more than the four
 * invitations above -- a resurrection offer, a summon-friend request, a castle door, a wedding, an
 * augmentation. Parking DialogBox without reading this would leave a dead player unable to accept
 * a resurrect, which is why the two had to be built together.
 *
 * ask_extra is the SystemMessageId, ask_obj the requester id the answer has to quote back, and
 * ask_name the first text argument where the message has one. No new fields: the invitation block
 * already carries a number, an id and a name, and this needs exactly those three. */
#define L2CHILL_ASK_CONFIRM 6           /* ConfirmDlg (0xed) D msgId, args, [D time], [D who] */

struct l2chill_chat_line {
    unsigned int id;                    /* 1-based; 0 is a slot never written */
    int type;                           /* Say2's channel */
    char name[L2CHILL_CHAT_NAME];       /* UTF-8, empty for a line with no speaker */
    char text[L2CHILL_CHAT_TEXT];       /* UTF-8 */
};

/* SYSTEM MESSAGES, from SystemMessage (0x64) -- the packet behind every "you hit for 412 damage",
 * "you have been resisted", "your HP has been restored".
 *
 * WHY THIS IS RAW AND NOT RENDERED TEXT. The message is an ID plus typed parameters, and the words
 * live in the client's own systemmsg-e.dat: "$c1 has given you $s2 damage" with the name and the
 * number filled in. The DLL could not produce the sentence without shipping that table, and it
 * should not want to -- what a combat HUD shows is not the sentence. "412" in red over the target
 * frame is the whole message, and the panel decides that from the id and the numbers.
 *
 * So this carries the packet, faithfully, and the page decides what any of it means. Nothing is
 * filtered here: a DLL that kept only the messages a HUD wanted today would need rebuilding the
 * first time somebody wanted one more, and the cost of keeping them all is one ring slot.
 *
 * NOT PUBLISHED PER MESSAGE. The DLL writes a slot and bumps a counter; the host notices on its
 * next pump and reads however many arrived since. In a fight that is the difference between one
 * snapshot per pump and one per sword swing.
 *
 * Three arguments covers every message a combat HUD reads -- the widest is "$c1 has given you $s2
 * damage" at two -- and the fourth and later are dropped rather than overrunning. */
#define L2CHILL_SYSMSG_MAX   48
#define L2CHILL_SYSMSG_ARGS   3
#define L2CHILL_SYSMSG_TEXT  32

/* The packet's own parameter types. Named here because the page needs them to know whether a
 * number is a number, an npc to look up, or a skill. */
#define L2CHILL_SYSARG_TEXT   0
#define L2CHILL_SYSARG_NUMBER 1
#define L2CHILL_SYSARG_NPC    2
#define L2CHILL_SYSARG_ITEM   3
#define L2CHILL_SYSARG_SKILL  4         /* two values: id and level */
#define L2CHILL_SYSARG_ZONE   7         /* three: x, y, z -- read past, never stored */

struct l2chill_sysmsg_arg {
    int type;
    int a, b;                           /* SKILL uses both; everything numeric uses `a` */
    char text[L2CHILL_SYSMSG_TEXT];     /* TYPE_TEXT only, UTF-8 -- a player's name, usually */
};

struct l2chill_sysmsg {
    unsigned int id;                    /* 1-based and monotonic; 0 is a slot never written */
    unsigned int msg;                   /* the SystemMessageId */
    int argc;                           /* how many of args[] are filled */
    struct l2chill_sysmsg_arg args[L2CHILL_SYSMSG_ARGS];
};

/* Quests. The game caps a character at 40 active; the extra is slack, and the packet's own
 * count is trusted no further than this array. */
#define L2CHILL_QUEST_MAX 64

/* Macros. The game's own limit is 48; 24 is what a window can show without becoming a list you
 * scroll to use, and the count is reported so the page can say when it is showing a subset. */
#define L2CHILL_MACRO_MAX      24
#define L2CHILL_MACRO_CMD_MAX  12

/* One line of a macro. `type` is the server's own: 1 skill, 3 action, 4 shortcut.
 *
 * The COMMAND STRING is kept even though d1 usually says the same thing, because for a typed
 * command it is the only content there is -- a macro line that says "/target Roxxy" has type 3,
 * d1 0, and everything that matters in the text. */
struct l2chill_macro_cmd {
    int type;
    unsigned int d1;                    /* skill id, or a page for a shortcut */
    int d2;
    char cmd[40];
};

struct l2chill_macro {
    unsigned int id;
    int icon;
    char acronym[12];
    char name[36];
    char descr[64];
    unsigned int cmd_count;
    struct l2chill_macro_cmd cmds[L2CHILL_MACRO_CMD_MAX];
};

/* WHAT THE WIRE SAYS ABOUT A QUEST, WHICH IS ALMOST NOTHING.
 *
 * QuestList (0x80) sends an id and one integer, and that integer is either the `cond` step or a
 * completed-state bitmask -- the server writes whichever is non-zero and does not say which it
 * chose. Everything a player wants to read (the name, the objective, the description) comes from
 * the client's own questname-e.dat, exactly as item tooltips come from itemname-e.dat.
 *
 * So this struct is deliberately thin. Widening it would mean inventing data. */
struct l2chill_quest {
    unsigned int id;
    unsigned int state;                 /* cond, or a completed-state bitmask */
};

/* Twelve per member rather than the forty a character can carry.
 *
 * This array is per MEMBER and there are nine of them, so every entry costs nine times what one
 * costs anywhere else in this file. Twelve is what a 252px row can show as icons without them
 * becoming decorative, and the packet's own count is trusted no further than this bound. A member
 * carrying more shows the first twelve, which is the same bargain the clan roster already makes.
 *
 * WHAT THE PLAYER IS ACTUALLY READING THESE FOR is whether the party is buffed, and that question
 * is answered by the first few icons or not at all. */
#define L2CHILL_PARTY_EFFECT_MAX 24   /* Interlude: 20 buffs + debuffs; 12 cut a member's 13th buff off */

/* Declared HERE rather than with the other list types further down, because l2chill_party_member
 * now embeds an array of these and a struct cannot contain a type declared after it. Nothing
 * else moved. */
struct l2chill_buff {
    unsigned int skill_id;
    int level;
    int seconds;               /* -1 means it does not expire */
};

struct l2chill_party_member {
    unsigned int obj;
    int level;
    int class_id;
    int race;
    int cur_hp, max_hp;
    int cur_mp, max_mp;
    int cur_cp, max_cp;
    char name[32];

    /* OUT OF PartySpelled (0xee), which the DLL was already receiving and throwing away.
     *
     * The parser took subject 2 for the summon and returned early on subject 1 with the note "a
     * player's, and nothing here wants those" -- true when it was written, and the reason the
     * party window could show health but never whether anyone was buffed. The packet arrives per
     * member with that member's object id in front of it, so the only new work is matching the id
     * against the roster below.
     *
     * NOT MERGED WITH THE ROSTER'S OWN UPDATE. PartySmallWindowUpdate and PartySpelled are
     * different packets arriving at different times, so a member's effects are written where they
     * are found and cleared only when that member leaves. Rebuilding them from the roster packet
     * would blank every icon each time somebody's health changed. */
    unsigned int effect_count;
    struct l2chill_buff effects[L2CHILL_PARTY_EFFECT_MAX];
    unsigned int target_obj;        /* what this member has selected (TargetSelected 0x29); 0 = nothing */
    unsigned int effects_at;        /* GetTickCount() when this member's PartySpelled last arrived (v51):
                                     * the effects' seconds were true THEN -- the reader counts down from it */
};

/* ONE THING ON THE RADAR.
 *
 * WORLD COORDINATES, NOT SCREEN ONES. The page is given where things ARE and works out where to
 * draw them, because the alternative is the DLL knowing how big the radar window is -- and that
 * is a number the player changes with a slider.
 *
 * `kind` rather than three lists: the page draws them all the same way and differs only in
 * colour, and one array with a tag is one publish rather than three. */
#define L2CHILL_BLIP_NPC     0
#define L2CHILL_BLIP_HOSTILE 1
#define L2CHILL_BLIP_PLAYER  2
#define L2CHILL_BLIP_ITEM    3

/* ONE LINE IN A SHOP. The same shape either way round -- what differs is whose count it is and
 * which id the answer quotes back. */
struct l2chill_shop_item {
    unsigned int obj_id;                /* the SELL side needs it; 0 on a buy list */
    unsigned int item_id;
    int count;                          /* stock, or how many you carry; 0 is unlimited on a buy */
    int enchant;
    unsigned int body_part;
    int price;
};

/* ONE SIDE OF ONE LINE of an exchange. Enchant is carried because a multisell can demand a +3
 * weapon and give back a +3 one, and an exchange that ignored it would be describing a different
 * trade from the one the server will make. */
struct l2chill_msell_part {
    unsigned int item_id;
    int count;
    int enchant;
};

struct l2chill_msell_entry {
    unsigned int entry_id;              /* echoed back verbatim; it encodes the enchant level */
    unsigned int products;              /* as DECLARED, which may exceed what we kept */
    unsigned int ingredients;
    struct l2chill_msell_part give[L2CHILL_MSELL_PARTS];
    struct l2chill_msell_part get[L2CHILL_MSELL_PARTS];
};

struct l2chill_blip {
    unsigned int obj;
    int x, y;
    int z;                              /* world height -- lets a reader reject other floors */
    int kind;
    int dead;                           /* an npc the server said is down; drawn hollow */
    /* v48: enough to label a blip. type_id is the npc template id for a monster, the item id for
     * a ground item, and 0 for a player -- a reader resolves names from the client's decoded
     * npcname/itemname tables. name carries what the DLL already has: a player's name, or a
     * monster's server-side name / "Lv X*" title (empty for most, and for items). */
    unsigned int type_id;
    char name[28];
};

struct l2chill_clan_member {
    unsigned int obj;                   /* 0 when offline -- see the note in the DLL's parser */
    int level;
    int class_id;
    int online;
    int leader;                         /* the roster's `yellow` flag, which is what it means */
    char name[32];
};

struct l2chill_clan_skill {
    unsigned int id;
    int level;
};

struct l2chill_pet_item {
    unsigned int obj_id;
    unsigned int item_id;
    int count;
    int enchant;
    int equipped;
    unsigned int body_part;
};

struct l2chill_item {
    unsigned int obj_id;                /* what UseItem needs, and the only stable handle */
    unsigned int item_id;               /* what the name and the icon are looked up by */
    int count;
    int enchant;
    int equipped;
    unsigned int body_part;             /* which paperdoll slot it belongs to, 0 for none */
    /* SHADOW AND TIME-LIMITED ITEMS: minutes of life left, and -1 for everything else.
     *
     * It is the last of the 36 bytes and was being read past rather than read. There is nowhere
     * else to get it: the duration in our own item table is the STARTING life, and what a
     * player wants to know is how much of it is gone. */
    int mana;
};

struct l2chill_skill {
    unsigned int id;
    int level;
    int passive;
    int disabled;
};


enum l2chill_input_type {
    L2CHILL_IN_MOUSE_MOVE = 1,
    L2CHILL_IN_MOUSE_DOWN,
    L2CHILL_IN_MOUSE_UP,
    L2CHILL_IN_MOUSE_WHEEL,
    L2CHILL_IN_KEY_DOWN,
    L2CHILL_IN_KEY_UP,
    L2CHILL_IN_CHAR,
    L2CHILL_IN_FOCUS,          /* value = 1 gained, 0 lost */
    L2CHILL_IN_MOUSE_LEAVE
};

struct l2chill_input_event {
    unsigned int type;         /* l2chill_input_type */
    int x, y;                  /* panel-relative pixels, for mouse events */
    int button;                /* 0 left, 1 middle, 2 right */
    int delta;                 /* wheel delta, or focus value */
    unsigned int modifiers;    /* cef_event_flags_t */
    unsigned int key;          /* virtual key code, or character for CHAR */
};

struct l2chill_frame_header {
    unsigned int magic;        /* L2CHILL_FRAME_MAGIC */
    unsigned int version;      /* L2CHILL_FRAME_VERSION */
    volatile unsigned int seq; /* seqlock; odd = write in progress */
    int width;                 /* pixels */
    int height;                /* pixels */
    int pitch;                 /* bytes per row, BGRA32 */
    unsigned int alive;        /* host heartbeat counter; stalls if the host died */
    /* Reused former padding (never written before, so no layout change and old readers that ignored
     * it still work): the server-stated cast time in ms of OUR last confirmed cast (MagicSkillUser
     * hitTime). Published alongside cast_skill/cast_reuse under the cast_seq bump. Lets the bot hold
     * off a target change for the EXACT cast duration instead of a fixed guess. 0 = not yet set. */
    unsigned int cast_time;

    /* WHAT ACTUALLY CHANGED IN THE LAST PAINT, and why this exists.
     *
     * CEF hands OnPaint a list of dirty rectangles and the host ignored it: every paint copied
     * the WHOLE surface into this section, and the DLL then copied the whole surface again into
     * its D3D texture. At 1920x1080 that is 8.3 MB twice, about ten times a second, for a health
     * bar moving one pixel -- and continuously while a window is being dragged. On the standing
     * constraint of three clients on two cores, that is most of a core doing memcpy.
     *
     * So the host now publishes the UNION of the dirty rects and copies only those rows. The DLL
     * locks and uploads only that region, which for a MANAGED texture also limits what the
     * driver re-sends to the GPU.
     *
     * frame_id INCREMENTS ONCE PER PUBLISH and is the correctness half. A partial update is only
     * valid if the reader applied every earlier one -- miss a frame and the region it carried is
     * lost for good, leaving a stale rectangle on screen forever. The DLL compares this against
     * the last id it applied and falls back to a full copy whenever they are not consecutive,
     * which covers a dropped frame, a torn read, a rebuilt texture and the first frame after a
     * resize without needing a special case for any of them. */
    unsigned int dirty_x, dirty_y, dirty_w, dirty_h;
    unsigned int frame_id;

    volatile unsigned int in_head;   /* written by the client only */
    volatile unsigned int in_tail;   /* written by the host only */

    /* The session keys the login server issued to THIS login, read off the wire by the DLL.
     *
     * A shared secret between the login server, the game server and exactly one client already
     * exists: the client proves itself with these four values, and the game server keeps them
     * on L2GameClient. So the panel can prove which account it belongs to without the player
     * typing anything, without correlating an address (NAT-proof) and without a second window
     * (dual-box proof, since they are per-login rather than per-machine).
     *
     * 128 bits, which is the first thing in this feature that actually proves something.
     *
     * NO PASSWORD IS INVOLVED. Credentials go to the LOGIN server on a connection we never
     * touch; what is read here is the post-authentication token, on the GAME connection, which
     * is exactly what a pairing proof should be. See instructions-from-macos-autopair-5.txt.
     *
     * session_seq is the publish barrier: written last, and non-zero once every field below it
     * is complete. The reader compares it against what it last acted on.
     */
    volatile unsigned int session_seq;
    int play_key1, play_key2, login_key1, login_key2;   /* signed, as Java holds them */
    char account[48];                                   /* NUL-terminated, ASCII */

    /* The character's own vitals, read from the game's packets by the DLL.
     *
     * A SEQLOCK, unlike the session above, because these change several times a second in
     * combat and the reader is a different process: odd means a write is in progress, even
     * means the fields below are consistent. The host reads the counter, reads the fields,
     * reads the counter again, and only believes them if it is even and unchanged.
     *
     * No server is involved in any of this and none ever will be -- the client already
     * receives every one of these numbers, and asking l2jchill.com to tell us what this
     * machine just heard would be a round trip for data already in memory. */
    /* PAGE -> CLIENT commands. The one direction that did not exist: the host has always been
     * able to tell the page things, and the page has never been able to answer.
     *
     * Deliberately a tiny fixed vocabulary rather than anything the page can compose. The page
     * runs on the player's machine and is editable by them, so it may ASK for one of the things
     * listed below and cannot describe an arbitrary action for the client to perform. Widening
     * this is a decision, not an implementation detail.
     *
     * The client executes these by SYNTHESISING INPUT -- the same keystrokes the player would
     * make. It never builds a packet: GameCrypt advances its key by packet size in both
     * directions, so an injected packet moves the server's counter while the client's stays put
     * and the session dies rather than degrades. */
    volatile unsigned int cmd_seq;      /* bumped when cmd_type below is new */
    unsigned int cmd_type;              /* L2CHILL_CMD_* */
    char cmd_arg[L2CHILL_CMD_ARG_MAX];  /* NUL-terminated; written before cmd_seq moves */
    /* The same command's numeric argument -- a skill id beside the skill's name. Both travel
     * because the client has two ways to act and picks at the last moment: a real packet when
     * it is certain of the cipher key, and typing the name when it is not. The page should not
     * have to know which, and would be wrong by the time it mattered anyway. */
    unsigned int cmd_num;

    /* CLIENT -> PAGE hotkeys. The DLL sees the keyboard; the page owns the windows.
     *
     * ALT-modified deliberately. The design asks for a bare "C" and "K", and that needs to know
     * whether the player is typing -- which we have no reliable way to answer: the chat line can
     * be opened with the mouse, and swallowing a letter mid-sentence would break chat outright.
     * Alt+letter cannot be confused with typing, so it needs no such answer. Bare letters become
     * available once the game's own windows are suppressed and the panel owns chat as well. */
    /* OUR OWN CASTS, from MagicSkillUser (0x48). The action bar's cooldown sweep is driven by
     * the reuse delay the SERVER states for the cast that actually happened -- not by a table
     * shipped alongside, which would be a second copy of the truth and wrong the moment a skill
     * is rebalanced. */
    volatile unsigned int cast_seq;
    unsigned int cast_skill;
    unsigned int cast_reuse;            /* milliseconds */

    /* WHAT EVERY KEY DOES, chosen by the player, one entry per action.
     *
     * This replaced three fixed schemes -- F keys, the number row, and Alt+number. The schemes
     * were an attempt to guess a habit, and a guess is what they stayed: a player who wanted
     * F1..F8 for skills and Q for their heal had no way to say so, and the three windows were
     * nailed to Alt+C, Alt+K and Alt+L whether or not those meant anything to them.
     *
     * The DLL has to hold this, because SWALLOWING A KEY IS SYNCHRONOUS -- the key either
     * reaches the game or it does not, and that decision cannot wait for a round trip to the
     * page. So the page owns the editor and the storage and pushes the table down; the DLL owns
     * the answer to "is this key mine", which is the only question asked at speed.
     *
     * An unbound action has vk 0. Two actions may not share a key -- the page enforces that,
     * because it is the side that can tell the player which one it took the key from. */
    struct l2chill_bind binds[L2CHILL_ACT_MAX];

    /* THE KEYED ROW'S BINDINGS: slot -> skill id, 0 for empty.
     *
     * Here so a keypress never leaves the DLL. It used to: the key went to the host, the host
     * to the page, the page decided which skill and asked for it back, and the answer returned
     * the same way -- with the page polling at 10 Hz in the middle of it. Correct, and far too
     * slow to fight with next to the client's own bar.
     *
     * Bindings change when a player drags a skill. Casting happens every second or so of a
     * fight. Putting the rare thing on the slow path and the frequent one on no path at all is
     * the only shape that makes sense, and it took measuring against the real bar to see it.
     *
     * Only the keyed row, because only the first row has keys. The others are clicked, and a
     * click is already going through the page to get here.
     *
     * A SLOT HOLDS A SKILL ID OR AN ITEM ID, and L2CHILL_BAR_ITEM below says which. One array
     * rather than a parallel bar_kind[12], because that would move every field after it and
     * make an old host and a new DLL disagree about the whole frame. This costs one bit of an
     * id space that reaches ~10,000 in this chronicle, and no layout change at all. */
    unsigned int bar_slot[12];

    /* A KEY THE DLL TOOK AND DID NOT ACT ON ITSELF -- the action, not the key.
     *
     * It used to carry the virtual key code, which worked only because the mapping from key to
     * meaning was a constant both sides hard-coded. With the binds above it is the player's, so
     * a key code tells the page nothing: two players pressing F5 mean different things. The
     * side that resolved the binding is the side that should say what it resolved to. */
    volatile unsigned int hotkey_seq;
    unsigned int hotkey;                /* an L2CHILL_ACT_* value */

    volatile unsigned int vitals_seq;
    int level;
    int cur_hp, max_hp;
    int cur_mp, max_mp;
    int cur_cp, max_cp;
    int class_id;                                       /* -1 = not known */
    int race_id;                                        /* -1 = not known; 0..4 per Race.java */
    /* Total experience, as a 64-bit value split in two because the packet's is a writeQ and
     * because this struct is shared with a C++ side that must agree on the layout exactly.
     * A total is meaningless on its own -- the page turns it into a percentage using the
     * level thresholds in gamedata.js, which is where the exp table lives. */
    unsigned int exp_lo, exp_hi;

    /* THE CHARACTER SHEET, and every number on it comes out of the same UserInfo packet the
     * vitals do -- no server call, no second source. Worth stating because it is not obvious:
     * the two paperdoll blocks write the same field COUNT whichever dress-me branch runs, so
     * nothing between curMp and the title moves, and all of this sits at fixed offsets.
     * client/proxy/test-packets.c builds the packet from the Java and pins each one. */
    int str_, dex_, con_, int_, wit_, men_;
    int sp;
    int cur_load, max_load;
    int p_atk, p_def, m_atk, m_def;
    int accuracy, evasion, critical;
    int atk_spd, cast_spd, speed;
    int karma, pk_kills, pvp_kills;
    int recom_have, recom_left;

    /* THE DYES, out of HennaInfo (0xe4), and they were called underivable in the sheet's own
     * comment until somebody looked for the packet.
     *
     * The argument there was sound and the conclusion was wrong: UserInfo carries the FINAL
     * attribute, dye bonus already folded in, and the base value lives in the server's class
     * templates -- so the delta genuinely cannot be worked out from what the sheet had. It does
     * not have to be. HennaInfo states the six bonuses outright, as bytes, and EnterWorld sends
     * one unprompted at login. It was a packet we were not reading, not a number that did not
     * exist.
     *
     * dye_count is how many symbols are equipped -- three slots in this chronicle -- so a
     * character with dyes whose bonuses happen to be zero still reads as dyed rather than as
     * having none. */
    int dye_str, dye_dex, dye_con, dye_int, dye_wit, dye_men;
    int dye_count;

    char char_name[32];                                 /* NUL-terminated, ASCII */

    /* THE TARGET. Assembled from three packets rather than one, because no single packet says
     * all of it:
     *
     *   MyTargetSelected (0xa6)  which object, and its level RELATIVE to ours -- the client is
     *                            sent the difference, so the absolute level is that plus our
     *                            own, and no name table is needed to show it
     *   NpcInfo (0x16)           the name, when the server sends one, and whether it is
     *                            attackable -- which is what decides a red frame or a green one
     *   StatusUpdate (0x0e)      the HP, for the object id above. The server sends one straight
     *                            after a target select, so the bar is filled before the first hit
     *
     * obj is the whole state: zero means nothing is targeted, and the panel hides the frame.
     * Kept a seqlock for the same reason as the vitals -- HP moves several times a second and
     * the reader is another process. */
    volatile unsigned int target_seq;
    unsigned int target_obj;                            /* 0 = nothing targeted */
    /* NpcInfo's template id, with the 1000000 bias the packet carries already removed. This is
     * the key into npcname-e.dat, which is where a monster's REAL name lives -- the server
     * names only the few it overrides, and an unmodified client looks up the rest itself. The
     * DLL passes the number and the page does the lookup: a 6,469-entry table has no business
     * being in the client's network thread, and the page can load it as an ordinary script. */
    unsigned int target_npc_id;                         /* 0 = not known */
    int target_level;                                   /* 0 when it could not be derived */
    int target_cur_hp, target_max_hp;
    int target_hostile;                                 /* NpcInfo's isAttackable */
    char target_name[32];                               /* may be empty; see the DLL's parser */

    /* Written by the HOST, from the rectangles the page declares; read by the DLL in
     * panel_hit(). A seqlock again, and for once a cheap one -- this changes when the layout
     * changes, which is orders of magnitude less often than it is read. */
    /* CAPTURE EVERYTHING -- set while the player is rearranging the HUD.
     *
     * Dragging was impossible without it, and the reason is a lag the alpha test cannot see
     * past. Click ownership is decided by the alpha of the pixel under the cursor in the LAST
     * frame the browser published, which is up to a tenth of a second old. During a drag the
     * card is chasing the cursor, so the cursor is repeatedly over pixels where the card is not
     * yet -- the DLL calls those the game's, stops forwarding the move, and the drag dies about
     * two frames in. Every attempt to drag looked like the panel ignoring the mouse.
     *
     * While this is set, panel_hit() answers yes for the whole surface: no alpha test, no
     * pass-through list. The game receives nothing, which is also correct -- without it a drag
     * across the screen would send the character running after it. */
    volatile unsigned int capture_all;

    /* DOES THE PAGE ACTUALLY WANT THE KEYBOARD RIGHT NOW?
     *
     * Keyboard ownership used to be decided by the last click: click a panel pixel and the DLL
     * took the WHOLE keyboard from the game until you clicked back on the world. Clicking a tab
     * is not a request to type, so the cost of that was the game going deaf -- WASD, the game's
     * own hotkeys, all of it -- with nothing on screen saying why. The keybind editor made it
     * visible: a key captured fine, then the same key pressed again went to the page instead of
     * firing the slot it had just been bound to, and it read as "binding does not work".
     *
     * The page knows: it wants the keyboard while a text field has focus and while the keybind
     * editor is waiting for a press, and at no other time. So it says so, and clicking away
     * still clears it as a manual way out if the page ever fails to. */
    volatile unsigned int kbd_want;

    /* WHAT SIZE THE CLIENT'S BACK BUFFER IS NOW -- the DLL asks, the host resizes.
     *
     * The browser surface used to be whatever the launcher passed at startup, for the life of
     * the process, and nothing ever changed it. That was invisible while the client only ever
     * ran at one resolution. Switching to windowed makes the window BIGGER than fullscreen on
     * this machine (1332x833 against 1280x800), so the panel covered the top-left of the window
     * and the strip past it had no panel in it at all: nothing could be dragged there and every
     * click fell through to the game. It read as the HUD being "blocked".
     *
     * The section is allocated for L2CHILL_FRAME_MAX_W x MAX_H now, so a resize changes only
     * width/height/pitch inside a buffer that never moves -- no remapping, no window where one
     * side has the old view and the other the new. That is the whole reason for version 24. */
    volatile unsigned int want_w;
    volatile unsigned int want_h;

    /* Buffs. A seqlock like the others: the list is rewritten whole on each packet and the
     * reader is another process. */
    volatile unsigned int buffs_seq;
    unsigned int buff_count;
    struct l2chill_buff buffs[L2CHILL_BUFF_MAX];

    /* Skills. Changes rarely -- on learning, on a class change -- but the same seqlock, because
     * the cost of one is nothing and the alternative is a special case. */
    volatile unsigned int items_seq;
    unsigned int item_count;
    unsigned int item_dropped;          /* how many did not fit, so the panel can say so */
    struct l2chill_item items[L2CHILL_ITEM_MAX];

    volatile unsigned int skills_seq;
    unsigned int skill_count;
    struct l2chill_skill skills[L2CHILL_SKILL_MAX];

    /* THE PET OR SERVITOR.
     *
     * pet_obj is the whole state: zero means nothing is out, and the panel closes its window.
     *
     * pet_show_seq is separate and is the OPEN TRIGGER. Double-clicking your own pet runs
     * onAction on the server, which answers with PetStatusShow (0xB0) -- a packet whose entire
     * meaning is "open the pet window". A counter rather than a flag for the same reason the
     * hotkey is one: the page polls at 10 Hz and a flag would be missed or acted on twice.
     *
     * Note what 0xB0 does NOT carry: an object id. It says only which KIND. So it is read as
     * "open the window for whatever is latched", which is right because the server only sends it
     * to the owner and about the summon they just clicked. */
    volatile unsigned int pet_seq;
    unsigned int pet_show_seq;
    unsigned int pet_obj;                               /* 0 = nothing summoned */
    unsigned int pet_npc_id;                            /* the 1000000 bias removed */
    int pet_summon;                                     /* 1 servitor, 0 pet -- see summonType */
    int pet_level;
    int pet_cur_hp, pet_max_hp;
    int pet_cur_mp, pet_max_mp;
    /* For a PET these are the feed level. For a SERVITOR the same two fields carry the crystal
     * upkeep interval instead, which is why the panel hides the bar rather than labelling it. */
    int pet_fed, pet_max_fed;
    unsigned int pet_exp_lo, pet_exp_hi;
    unsigned int pet_expthis_lo, pet_expthis_hi;
    unsigned int pet_expnext_lo, pet_expnext_hi;
    int pet_weight, pet_max_weight;                     /* weight is 0 for a servitor */
    /* Only PetInfo (0xb1) carries these. PetStatusUpdate has none of them, so they go stale
     * between one 0xb1 and the next -- which is the honest state of the client's own window. */
    int pet_p_atk, pet_p_def, pet_m_atk, pet_m_def;
    int pet_acc, pet_eva, pet_crit, pet_speed, pet_atk_spd, pet_cast_spd;
    char pet_name[32];
    unsigned int pet_item_count;
    struct l2chill_pet_item pet_items[L2CHILL_PET_ITEM_MAX];
    /* WHAT IS ON THE SUMMON, out of PartySpelled (0xee) -- the same packet that carries a party
     * member's buffs, and the reason this needed no new server support.
     *
     * A summon's effects are sent to its OWNER through PartySpelled whether or not the owner is
     * in a party: updateEffectIcons builds one unconditionally when the subject is a summon, and
     * only falls back to the in-party test for a player. So the packet is always there to read;
     * we simply were not reading it.
     *
     * struct l2chill_buff is reused rather than a pet-shaped copy of it. The wire carries a skill
     * id, a level and a duration in seconds, which is exactly what a buff is here, and a second
     * identical struct is a second thing to keep in step for no gain. The one difference worth
     * knowing is that PartySpelled's duration is ALREADY in seconds where the player's own comes
     * in milliseconds -- see the parser. */
    unsigned int pet_effect_count;
    struct l2chill_buff pet_effects[L2CHILL_PET_EFFECT_MAX];

    /* THE MACRO BEING CREATED, which needs a block of its own because it is the first command
     * whose argument is bigger than cmd_arg's 48 bytes: a name and up to a dozen skill ids.
     *
     * Written by the host when it parses "macro-make=", read by the DLL on the next command.
     * NOT under a seqlock, unlike everything else in this file, and that asymmetry is worth
     * naming: every other block is state the DLL PUBLISHES and the page reads continuously,
     * where this is an argument the host writes once and the DLL reads once, ordered by the
     * cmd_seq bump that follows it. The barrier before that bump is what makes it visible.
     *
     * Skill ids only. The packet can carry actions and typed commands too, and the page has no
     * way to describe either that would not be a second vocabulary to validate -- see the note
     * on L2CHILL_CMD_ARG_MAX about what the page is allowed to say. */
    char macro_make_name[36];
    unsigned int macro_make_count;
    struct l2chill_macro_line macro_make_lines[L2CHILL_MACRO_MAKE_MAX];

    /* THE CLAN. Everything but the war list arrives unprompted at login, in one
     * PledgeShowMemberListAll -- header and full roster in a single packet -- so a window opened
     * at any time after that already has something true to draw. */
    /* THE PARTY.
     *
     * party_leader_obj is the leader's object id and there is NO per-member flag: the client is
     * told the id in the header and compares. And the list never contains the receiving player,
     * so a leader id matching nobody in it means the PLAYER is the leader -- that is the only
     * way to detect it, and it is why party_count is "others" rather than "members".
     *
     * Nothing restores this at login. A party is in-memory server state and logging out leaves
     * it, so the window starts empty every session and is built purely from live traffic. */
    volatile unsigned int macro_seq;
    unsigned int macro_count;           /* how many we hold */
    unsigned int macro_total;           /* how many the server says there are */
    struct l2chill_macro macros[L2CHILL_MACRO_MAX];

    volatile unsigned int quest_seq;
    unsigned int quest_count;
    struct l2chill_quest quests[L2CHILL_QUEST_MAX];

    volatile unsigned int party_seq;
    unsigned int party_leader_obj;
    int party_loot;                     /* L2Party's ITEM_* -- fixed for the party's whole life */
    unsigned int party_count;           /* members OTHER than the player */
    struct l2chill_party_member party_members[L2CHILL_PARTY_MAX];

    volatile unsigned int clan_seq;
    unsigned int clan_id;               /* 0 = not in a clan */
    unsigned int clan_crest_id;
    unsigned int clan_ally_id;
    int clan_level;
    int clan_castle;                    /* castle or fort id, 0 for none */
    int clan_hall;
    int clan_rank;                      /* the server's TOP rate */
    int clan_reputation;
    int clan_at_war;
    char clan_name[32];
    char clan_leader[32];
    char clan_ally_name[32];
    unsigned int clan_member_count;
    unsigned int clan_member_dropped;   /* how many did not fit, so the page can say so */
    struct l2chill_clan_member clan_members[L2CHILL_CLAN_MEMBER_MAX];
    unsigned int clan_skill_count;
    struct l2chill_clan_skill clan_skills[L2CHILL_CLAN_SKILL_MAX];
    unsigned int clan_war_count;
    char clan_wars[L2CHILL_CLAN_WAR_MAX][32];

    /* CHAT RECEIVED. chat_total counts every line that has ever arrived, so the ring slot for
     * line N is (N-1) % L2CHILL_CHAT_MAX and a reader knows both where to start and how much it
     * missed while it was not looking. */
    volatile unsigned int chat_seq;
    unsigned int chat_total;
    struct l2chill_chat_line chat[L2CHILL_CHAT_MAX];

    /* CHAT SENT. Its own block rather than cmd_arg, which is 48 bytes and would truncate an
     * ordinary sentence -- the same reason macro creation has one. Read only when the command
     * says so, and written before the barrier that publishes it. */
    /* SYSTEM MESSAGES. Same ring shape as chat and for the same reason: they never stop, and only
     * the recent ones mean anything. sys_total counts every one that has arrived. */
    volatile unsigned int sys_seq;
    unsigned int sys_total;
    struct l2chill_sysmsg sys[L2CHILL_SYSMSG_MAX];

    /* A YES/NO THE GAME IS WAITING ON: a party invitation, a clan or alliance invitation, a
     * friend request, a trade request.
     *
     * WHY THE PANEL NEEDS THESE AT ALL. Every one of them is answered by a packet the panel could
     * already send -- accept and decline have been in the action list for most of them since the
     * bar was built. What the panel could not do was KNOW it had been asked, so the only thing on
     * screen offering the choice was the client's own dialog, which is one of the windows the HUD
     * replacement is supposed to have retired.
     *
     * ONE SLOT, NOT A QUEUE, which matches what the game does: the client shows one of these at a
     * time and a second invitation while one is open is dropped by the server anyway. A slot also
     * means a stale ask cannot pile up behind a fresh one -- the newest question is the only one
     * worth answering.
     *
     * NOTHING HERE EXPIRES IT. The server times these out silently and says nothing when it does,
     * so the panel dismisses on its own clock; a dialog answered late sends a packet the server
     * ignores, which is exactly what the client's own dialog does too. */
    /* THE CREST WE HAVE, from PledgeCrest (0x6c). crest_len is 0 until one arrives -- a clan may
     * genuinely have none, and the window draws its initial for that case rather than a blank. */
    volatile unsigned int crest_seq;
    unsigned int crest_id;
    unsigned int crest_len;
    unsigned char crest[L2CHILL_CREST_BYTES];

    /* THE CREST BEING SET, for RequestSetPledgeCrest (0x53). Its own block for the same reason
     * the chat line has one: cmd_arg is 48 bytes. A length of 0 is meaningful and is how the game
     * deletes a crest, so it is sent rather than treated as "nothing to do". */
    unsigned int set_crest_len;
    unsigned char set_crest[L2CHILL_CREST_BYTES];

    /* THE PAGE AN NPC SENT. html_obj is the npc's object id, which the bypass needs and which
     * also says which NPC the page belongs to when two are open in quick succession. */
    volatile unsigned int html_seq;
    unsigned int html_obj;
    unsigned int html_len;              /* UTF-8 bytes; 0 when there is nothing to show */
    char html[L2CHILL_HTML_MAX];

    /* THE LINK THE PLAYER PRESSED, on its way back. Its own block for the same reason the chat
     * line has one, and doubly so: this string is a server-issued token and must survive intact. */
    char bypass[L2CHILL_BYPASS_MAX];

    volatile unsigned int ask_seq;
    int ask_kind;                               /* L2CHILL_ASK_*, 0 when nothing is pending */
    unsigned int ask_obj;                       /* the asker, where the packet carries an id */
    int ask_extra;                              /* the party invitation's loot rule */
    char ask_name[36];                          /* the asker's name, or the clan's */

    int say_type;                               /* an L2CHILL_CHAT_* channel */
    char say_text[L2CHILL_CHAT_TEXT];           /* UTF-8 */
    char say_to[L2CHILL_CHAT_NAME];             /* the whisper's recipient; empty otherwise */

    /* ONE CLAN MEMBER, IN DETAIL -- the four things the roster packet does not carry, answered
     * per member by PledgeReceiveMemberInfo (0xfe 0x3d) and PledgeReceivePowerInfo (0xfe 0x3c).
     *
     * A SINGLE SLOT, not a table. Both packets are replies to "tell me about this one", the
     * window shows one member at a time, and a cache keyed by name would have to be invalidated
     * on every promotion and every rename. The name is carried so a reply that arrives after the
     * player has clicked somebody else can be recognised as stale and dropped, rather than drawn
     * under the wrong person -- which is the only real hazard in a request/reply of this shape. */
    volatile unsigned int clan_detail_seq;
    char clan_detail_name[32];
    char clan_detail_title[32];
    char clan_detail_sub[32];           /* the sub-pledge's name, or the clan's for the main one */
    char clan_detail_appr[32];          /* apprentice or sponsor; empty when there is neither */
    int clan_detail_pledge_type;        /* 0 is the main clan; the rest are the academies etc. */
    int clan_detail_grade;              /* 1..9, 1 being the leader's */
    int clan_detail_privs;              /* the CP_ bitmask, or -1 before power info has arrived */

    /* THE RANK TABLE, from PledgePowerGradeList (0xfe 0x3b): one row per grade with how many
     * members hold it. Nine because that is the game's own number of grades. */
    volatile unsigned int clan_grade_seq;
    unsigned int clan_grade_count;
    struct { int rank; int members; } clan_grades[9];

    /* WHAT ONE RANK MAY DO, from ManagePledgePower (0x30) -- the answer to PLEDGE_RANKPRIVS.
     *
     * rank_privs_of is the grade the DLL asked about, not one the packet carried: the reply has
     * no room for it. A page that has since asked about another rank compares the two and drops
     * the stale answer instead of drawing it under the wrong heading. */
    /* THE RADAR. Nothing here is newly parsed: the DLL has cached npcs, players and ground items
     * since Next Target and Pick Up were built, and made every decision about them itself. This
     * is the same knowledge handed over so the page can draw it.
     *
     * SIXTY-FOUR, NEAREST FIRST. A town square holds far more than that and a radar showing two
     * hundred blips is a smear; the ones that matter are the close ones, and the DLL is already
     * sorting by distance to answer "the nearest monster".
     *
     * radar_heading is the client's own 0..65535, straight off UserInfo. Converting it to degrees
     * here would be a decision about how to draw, which belongs on the other side. */
    /* THE SHOP THAT IS OPEN, if one is. Cleared to _NONE when the window closes, because a stale
     * price list is worse than none: the player would be buying from a shop they have walked
     * away from. */
    volatile unsigned int shop_seq;
    int shop_kind;                      /* L2CHILL_SHOP_* */
    unsigned int shop_list_id;          /* quoted back in the answer, and the server checks it */
    int shop_money;                     /* our adena, as the shop packet reports it */
    unsigned int shop_count;
    unsigned int shop_dropped;          /* did not fit, so the page can say so */
    struct l2chill_shop_item shop[L2CHILL_SHOP_MAX];

    /* THE EXCHANGE LIST THAT IS OPEN. Same lifetime rules as the shop: cleared when the player
     * leaves, because a trade list from an npc they walked away from is worse than none. */
    volatile unsigned int msell_seq;
    unsigned int msell_list_id;
    int msell_page;
    int msell_finished;                 /* the server's flag: this is the last page */
    unsigned int msell_count;
    unsigned int msell_dropped;
    struct l2chill_msell_entry msell[L2CHILL_MSELL_MAX];

    volatile unsigned int radar_seq;
    int radar_x, radar_y;               /* where we are, in world coordinates */
    int radar_z;                        /* our world height, to compare against each blip's z */
    int radar_heading;                  /* 0..65535, 0 is east and it counts anticlockwise */
    unsigned int radar_count;
    struct l2chill_blip radar[L2CHILL_RADAR_MAX];

    volatile unsigned int rank_privs_seq;
    int rank_privs_of;                  /* the grade this mask belongs to, 0 when never asked */
    int rank_privs;                     /* the CP_ bitmask */

    volatile unsigned int passthru_seq;
    unsigned int passthru_count;                        /* <= L2CHILL_PASSTHRU_MAX */
    struct l2chill_rect passthru[L2CHILL_PASSTHRU_MAX];

    struct l2chill_input_event in_ring[L2CHILL_INPUT_CAP];

    /* NOTIFY LOCATOR (v49). The chat[] and sys[] rings sit deep in this struct, past the clan/party/
     * quest/macro blocks the farm brain never mirrors. Rather than have the Python side transcribe
     * all of that just to reach two offsets, the DLL writes those offsets here and the reader finds
     * this block by scanning for notify_magic. notify_magic is written LAST (after a barrier) so a
     * reader that sees it is guaranteed to see valid offsets. */
    unsigned int notify_magic;      /* L2CHILL_NOTIFY_MAGIC once the DLL has filled the offsets */
    unsigned int notify_chat_off;   /* byte offset of chat_seq from the header start */
    unsigned int notify_sys_off;    /* byte offset of sys_seq  from the header start */

    /* FISHING (farm-brain fishing mode). Mirrors the ExFishing* family (0xFE 0x13..0x16):
     * fish_state 0 = not fishing, 1 = rod cast (ExFishingStart), 2 = a fish is on (StartCombat /
     * HpRegen), 3 = ended (ExFishingEnd, fish_win says how). Seqlocked on fish_seq; located by
     * the Python reader through fish_magic/fish_off exactly like the notify locator above. */
    volatile unsigned int fish_seq;
    int fish_state;
    int fish_obj;                   /* fisher object id from the packet */
    int fish_type;                  /* ExFishingStart fish/lure type */
    int fish_hp;                    /* fish HP left */
    int fish_time;                  /* seconds left */
    int fish_mode;                  /* HpRegen hpMode: 1 = fish pulling (Reeling), 0 = resting (Pumping) */
    int fish_good;                  /* HpRegen goodUse: 1 = last action was right, 2 = wrong */
    int fish_anim;                  /* HpRegen anim: 1 = pumping, 2 = reeling */
    int fish_penalty;               /* HpRegen penalty */
    int fish_color;                 /* HpRegen hpBarColor */
    int fish_deceptive;             /* StartCombat deceptiveMode */
    int fish_lure;                  /* StartCombat lureType */
    int fish_win;                   /* ExFishingEnd win flag (-1 while fishing) */
    int fish_x, fish_y, fish_z;     /* ExFishingStart: where the float landed = the water's direction */
    unsigned int fish_updates;      /* fishing packets seen, any kind (a 'something changed' counter) */
    unsigned int fish_magic;        /* L2CHILL_FISH_MAGIC once fish_off is valid */
    unsigned int fish_off;          /* byte offset of fish_seq from the header start */

    /* AGGRO ring: who hit / cast on US or on OUR SUMMON, from Attack (0x05) and MagicSkillUse
     * (0x48). Entry N (1-based, from aggro_total) is slot (N-1) % MAX = {attacker, target}. The
     * farm brain reads it to pick the mob that is actually on us / on the cat instead of the
     * nearest one. Seqlocked; located through aggro_magic / aggro_off like the fish block. */
    volatile unsigned int aggro_seq;
    unsigned int aggro_total;
    unsigned int aggro_self_obj;    /* our own object id (UserInfo), so the reader can tell "me" */
    unsigned int aggro[L2CHILL_AGGRO_MAX][3];       /* attacker, target, skill id (0 = a plain hit) */
    unsigned int aggro_magic;
    unsigned int aggro_off;

    /* HOTKEYS + PLAYER INPUT (assist mode). The bot writes up to 4 virtual-key codes it wants
     * to hear about; the DLL polls them every frame while the game window is in front and, on
     * a press (up -> down edge), stores the key and bumps hk_seq. player_act_ms is GetTickCount()
     * of the last packet the CLIENT ITSELF sent that means "the player did something" (a click on
     * something, an attack, a skill, a move, an item) -- injected packets never pass that path, so
     * this is the player's hand and nothing else. Located through hk_magic / hk_off. */
    unsigned int hk_watch[L2CHILL_HOTKEY_MAX];      /* virtual-key codes to watch (0 = unused) */
    volatile unsigned int hk_seq;   /* bumps on every press of a watched key */
    unsigned int hk_last;           /* the key of the latest press */
    unsigned int hk_mods;           /* modifier bits at that press: 1 shift, 2 ctrl, 4 alt */
    unsigned int player_act_ms;     /* GetTickCount() of the player's last own action packet */
    unsigned int hk_magic;
    unsigned int hk_off;
    unsigned int party_magic;       /* L2CHILL_PARTY_MAGIC once party_off is valid */
    unsigned int party_off;         /* byte offset of party_seq from the header start */
    unsigned int ask_off;           /* byte offset of ask_seq (the pending invitation) */
};

/* Pixels follow immediately after the header: height * pitch bytes, BGRA32,
 * top-left origin -- the layout CefRenderHandler::OnPaint hands us. */
#define L2CHILL_FRAME_PIXELS(hdr) ((unsigned char *)((struct l2chill_frame_header *)(hdr) + 1))

#define L2CHILL_FRAME_BYTES(w, h) \
    (sizeof(struct l2chill_frame_header) + (size_t)(w) * (size_t)(h) * 4u)

#endif /* SHAREFRAME_H */
