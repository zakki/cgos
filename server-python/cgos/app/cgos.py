# The MIT License
#
# Copyright (C) 2009 Don Dailey and Jason House
# Copyright (c) 2022 Kensuke Matsuzaki
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in
# all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
# THE SOFTWARE.

import asyncio
import datetime
import gzip
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import traceback
import zlib
from typing import Dict, List, Optional, Tuple

from gogame import Game, GoGame, Rule, sgf
from passlib.context import CryptContext
from util.logutils import getLogger
from util.timeutils import now_milliseconds, now_seconds, now_string

from .client import Client
from .config import SQLITE_TIMEOUT_SECONDS, Configs, MatchMode
from .rating import newrating, strRate

# Setup logger
logger = getLogger("cgos_server")

SKIP = 4
ENCODING = "utf-8"
ADMIN_USER = "admin"

# Return: -4  if str_move formatted wrong
# Return: -3  move to occupied square
# Return: -2  Position Super Ko move
# Return: -1  suicide
ERR_MSG = [
    "huh",
    "suicide attempted",
    "KO attempted",
    "move to occupied point",
    "do not understand syntax",
]

db: sqlite3.Connection
dbrec: Optional[sqlite3.Connection]

gme: Dict[int, GoGame] = dict()

_sgf_save_tasks: set[asyncio.Task[None]] = set()
_sgf_save_tails: Dict[int, asyncio.Task[None]] = dict()
_scheduled_game_tasks: set[asyncio.Task[None]] = set()
# Completed results awaiting a successful state database commit.
_pending_results: List[Tuple[int, str, str, str, str, str, int, int, str]] = []

defaultRatingAverage = 0.0
schedule_games_interval = 15.0

badUsers: List[str] = []
leeway: int
workdir: str
passctx: CryptContext

cfg: Configs


def joinMoves(moves: List[Tuple[str, int, Optional[str]]]) -> str:
    return " ".join([f"{m} {t}" for (m, t, i) in moves])


def joinAnalysis(moves: List[Tuple[str, int, Optional[str]]]) -> str:
    return "\n".join([i or "" for (m, t, i) in moves])


def initDatabase() -> None:
    if cfg.game_archive_database is not None and not os.path.exists(
        cfg.game_archive_database
    ):
        conn = sqlite3.connect(cfg.game_archive_database)
        conn.execute("create table games(gid int, dta, analysis)")
        conn.execute("create index white on games(gid)")
        conn.commit()
        conn.close()
        # conn.execute("ALTER TABLE games ADD COLUMN analysis")

    if not os.path.exists(cfg.database_state_file):

        conn = sqlite3.connect(cfg.database_state_file)

        conn.execute("create table gameid(gid int)")
        conn.execute(
            "create table password(name, pass, games int, rating, K, last_game, primary key(name) )"
        )
        conn.execute(
            "create table games(gid int, w, wr, b, br, dte, wtu, btu, res, final, primary key(gid))"
        )
        conn.execute("create index white on games(w)")
        conn.execute("create index black on games(b)")
        conn.execute("create table anchors(name, rating, primary key(name))")
        conn.execute("create table clients(name, count)")
        conn.execute("INSERT into gameid VALUES(1)")

        conn.commit()
        conn.close()


def openDatabase() -> None:
    global db
    global dbrec

    # Bound lock waits with the shared SQLITE_TIMEOUT_SECONDS constant.
    try:
        db = sqlite3.connect(cfg.database_state_file, timeout=SQLITE_TIMEOUT_SECONDS)
        # Let webuild readers keep their snapshot while results are committed.
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error as e:
        logger.error(f"Error opening {cfg.database_state_file} datbase.")
        raise Exception(e)

    if cfg.game_archive_database is not None:
        try:
            dbrec = sqlite3.connect(
                cfg.game_archive_database, timeout=SQLITE_TIMEOUT_SECONDS
            )
        except sqlite3.Error as e:
            logger.error(f"Error opening {cfg.game_archive_database} datbase.")
            raise Exception(e)
    else:
        logger.error("Skip game_archive_database")
        dbrec = None


# -------------------------------------------------
# vact - record of an active viewers
# key is a VID (viewer ID),  val is a socket number
# -------------------------------------------------
# obs - a hash indexed by gid - who is viewing?
# obs( gid ) - a list of viewers of this game
class ViewerList:
    vact: Dict[str, Client] = dict()  # key=vid, val=socket

    # obs( gid ) - a list of viewers of this game
    obs: Dict[int, List[str]] = dict()  # index by vid

    def __init__(self) -> None:
        pass

    def add(self, who: str, client: Client) -> None:
        self.vact[who] = client

    def remove(self, who: str) -> None:
        del self.vact[who]

    def addObserver(self, gid: int, who: str) -> None:
        if gid in self.obs:
            if who not in self.obs[gid]:
                self.obs[gid].append(who)
        else:
            self.obs[gid] = [who]

    def removeObservers(self, gid: int) -> None:
        if gid in self.obs:
            del self.obs[gid]

    def sendAll(self, msg: str) -> None:
        for who, v in list(self.vact.items()):
            v.send(msg)
            if not v.alive:
                logger.error(f"[{who}] disconnected")
                self.remove(who)

    def sendObservers(self, gid: int, msg: str) -> None:
        if gid not in self.obs:
            return
        for vk in self.obs[gid]:
            if vk not in self.vact:
                continue
            self.vact[vk].send(msg)


# -------------------------------------------------------------------------
#  act - internal currently active users.
#        A record exists if a user is logged on.
#        this is an array variable:  act(name) = [ list socket  msg_sent ]
# -------------------------------------------------------------------------
#  key is user_name
#  ---------------------
#  0:  socket
#  1:  msg_state
#  2:  gid          (or zero if none is being played)
#  3:  rating
#  4:  k


class ActiveUser:
    sock: Client
    msg_state: str
    gid: int
    rating: float
    k: float
    useAnalyze: bool

    def __init__(
        self,
        sock: Client,
        msg_state: str,
        gid: int = 0,
        rating: float = 0.0,
        k: float = 0.0,
    ) -> None:
        self.sock = sock
        self.msg_state = msg_state
        self.gid = gid
        self.rating = rating
        self.k = k
        self.useAnalyze = False


# -----------------------------------------------
# games - currently active games and their states
#
# -----------------------------------------------
#  key is gid
#  value is Game


act: Dict[str, ActiveUser] = dict()  # users currently logged on
games: Dict[int, Game] = dict()  # currently active games
ratingOf: Dict[str, str] = dict()  # ratings of any player who logs on
viewers = ViewerList()
admin: Dict[str, ActiveUser] = dict()  # users currently logged on


# a unique and temporary name for each login until a name is established
# ----------------------------------------------------------------------
sid = 0

# Bound the entire login handshake, including username and password waits.
LOGIN_TIMEOUT_SECONDS = 60.0
CONNECTION_CLOSE_TIMEOUT_SECONDS = 5.0


# send a message to a player without knowing the socket
# -----------------------------------------------------
def nsend(name: str, msg: str) -> None:
    global act
    if name in act:
        sok = act[name].sock
        sok.send(msg)
    else:
        logger.info(f"alert: Cannot find active record for {name}")


def is_admin(who: str) -> bool:
    return who.startswith(ADMIN_USER)


# -------------------------------------------------
# send an informational message out to all clients
# -------------------------------------------------
def infoMsg(msg: str) -> None:
    for who, v in list(act.items()):
        if v.msg_state != "protocol":
            soc = v.sock
            if not soc.send(f"info {msg}"):
                logger.error(f"[{who}] disconnected")
                soc.close()
                del act[who]

    # send message to viewing clients also
    # -------------------------------------
    viewers.sendAll(f"info {msg}")

    # send to admin
    for who, v in list(admin.items()):
        soc = v.sock
        if not soc.send(f"info {msg}"):
            logger.error(f"admin[{who}] disconnected")
            soc.close()
            del admin[who]


# write an SGF game record
# ---------------------------
def seeRecord(game: Game, res: str, dte: str, tme: str) -> Tuple[str, str]:

    global cfg

    s = ""

    s += f"{tme} {cfg.boardsize} {cfg.komi} {game.w}({game.white_rate}) {game.b}({game.black_rate}) {cfg.level} {joinMoves(game.moves)} "
    s += res

    a = joinAnalysis(game.moves)

    return s, a


def getAnchors() -> Dict[str, float]:
    global db

    anchors = dict()
    for nme, rat in db.execute("SELECT name, rating FROM anchors"):
        anchors[nme] = rat
    return anchors


def batchRate() -> None:

    global act
    global ratingOf
    global db

    anchors = getAnchors()

    tme = now_string()

    batch = db.execute('SELECT gid, w, b, res, dte  FROM games WHERE final == "n"')

    kRange = cfg.maxK - cfg.minK

    gid: int
    w: str
    b: str
    res: str
    dte: str
    wr: float
    br: float
    wk: float
    bk: float
    for gid, w, b, res, dte in batch:
        wr, wk = db.execute(
            "SELECT rating, K FROM password WHERE name = ?", (w,)
        ).fetchone()
        br, bk = db.execute(
            "SELECT rating, K FROM password WHERE name = ?", (b,)
        ).fetchone()

        if wk < cfg.minK:
            wk = cfg.minK
        if bk < cfg.minK:
            bk = cfg.minK

        # calculate white and black K strength (percentage of total K range)
        # used to calculate effective K for individual games and K reduction
        # ------------------------------------------------------------------
        wks = 1.0 - (wk - cfg.minK) / kRange
        bks = 1.0 - (bk - cfg.minK) / kRange

        weK = wk * bks  # white effective K for this game
        beK = bk * wks  # black effective K for this game

        if res[0] == "W":
            wres = 1.0
        elif res[0] == "B":
            wres = 0.0
        else:
            wres = 0.5
        bres = 1.0 - wres

        nwr = newrating(wr, br, wres, weK)
        nbr = newrating(br, wr, bres, beK)

        # reduce K based on strength of opponents K factor
        # but reduce it less if it's already below 32
        # ------------------------------------------------
        if wk <= 32.0:
            rf = 0.02
        else:
            rf = 0.04
        nwK = wk * (1.0 - rf * bks)

        if bk <= 32.0:
            rf = 0.02
        else:
            rf = 0.04
        nbK = bk * (1.0 - rf * wks)

        # limit K to minimum value
        # ------------------------
        if nbK < cfg.minK:
            nbK = cfg.minK
        if nwK < cfg.minK:
            nwK = cfg.minK

        # make sure anchors retain their ratings
        # --------------------------------------
        if w in anchors:
            nwr = anchors[w]
            nwK = cfg.minK
        if b in anchors:
            nbr = anchors[b]
            nbK = cfg.minK

        # update act record too
        # ---------------------
        if w in act:
            act[w].rating = nwr
            act[w].k = nwK
        if b in act:
            act[b].rating = nbr
            act[b].k = nbK
        wsrate = strRate(nwr, nwK)
        bsrate = strRate(nbr, nbK)
        ratingOf[w] = wsrate
        ratingOf[b] = bsrate

        with db:
            db.execute(
                "UPDATE password SET rating=?, K=?, last_game=?, games=games+1 WHERE name==?",
                (nwr, nwK, tme, w),
            )
            db.execute(
                "UPDATE password SET rating=?, K=?, last_game=?, games=games+1 WHERE name==?",
                (nbr, nbK, tme, b),
            )
            db.execute("""UPDATE games SET final="y" WHERE gid=?""", (gid,))

    db.commit()


RE_PASSWORD = re.compile(r"[^\d\w\.-]")


def test_password(password: str) -> str:

    if len(password) < 3:
        return "Password must be at least 3 characters."

    if cfg.hashPassword:
        return ""

    if password.isascii():
        # e  = "[^\d\w\.-]"
        if re.search(RE_PASSWORD, password):
            return "Password must only alphanumeric, underscore, hyphen, period or digits characters."
    else:
        return "Password must consist of only ascii characters."

    if len(password) > 16:
        return "Password limited to 16 characters."

    return ""


RE_NAME = re.compile(r"[^\d\w\.-]")


def valid_name(user_name: str) -> str:

    if user_name.isascii():
        # e = "[^\d\w\.-]"
        if re.search(RE_NAME, user_name):
            return "User name must only alphanumeric, underscore, hyphen, period or digits characters."
    else:
        return "User name must consist of only ascii characters."

    if len(user_name) < 3:
        return "User name must be 3 characters or more."

    if len(user_name) > 18:
        return "User name must be no more than 18 characters long."

    # user "1024" crashed original CGOS.
    if user_name[0].isdigit():
        return "User name must start alphabet. Consisting of only numbers is invalid."

    if user_name in badUsers:
        return "Not removing dead stones, many timeout, changed strength, or many similar programs. Change setting and try another name."

    return ""


# produce a printable rating from active record
# ---------------------------------------------
def rating(who: str) -> str:

    u = act[who]

    return strRate(u.rating, u.k)


def _saveSgf_sync(gid: int, game: Game, sc: Optional[str], err: str) -> None:

    dte = game.ctime.strftime("%Y-%m-%d")

    sgfString = sgf(
        game=game,
        serverName=cfg.serverName,
        level=cfg.level,
        rule=cfg.rule,
        boardsize=cfg.boardsize,
        komi=cfg.komi,
        gid=gid,
        res="?" if sc is None else sc,
        dte=dte,
        err=err,
    )

    dest_dir = os.path.join(
        cfg.htmlDir,
        cfg.sgfDir,
        game.ctime.strftime("%Y"),
        game.ctime.strftime("%m"),
        game.ctime.strftime("%d"),
    )

    os.makedirs(dest_dir, exist_ok=True)  # make directory if it doesn't exist

    if sc is None:
        # Save ongoing game as binary format for ranged request.
        lines = re.split("([^;]*;)", sgfString)
        lines = [e for e in lines if len(e) > 0]
        with open(f"{dest_dir}/{gid}.bin.tmp", "wb") as f:
            for line in lines:
                data = line.encode(ENCODING)
                comp = zlib.compress(data)
                if len(data) < len(comp):
                    f.write(len(data).to_bytes(4, "little", signed=True))
                    f.write(data)
                else:
                    f.write((-len(comp)).to_bytes(4, "little", signed=True))
                    f.write(comp)
        os.replace(f"{dest_dir}/{gid}.bin.tmp", f"{dest_dir}/{gid}.bin")

    temp_files = [f"{dest_dir}/{gid}.bin"]

    if cfg.compressSgf:
        with gzip.open(f"{dest_dir}/{gid}.sgf.gz.tmp", "wb") as f:
            f.write(sgfString.encode(ENCODING))
        os.replace(f"{dest_dir}/{gid}.sgf.gz.tmp", f"{dest_dir}/{gid}.sgf.gz")
        temp_files.append(f"{dest_dir}/{gid}.sgf")
    else:
        with open(f"{dest_dir}/{gid}.sgf.tmp", "wb") as f:
            f.write(sgfString.encode(ENCODING))
        os.replace(f"{dest_dir}/{gid}.sgf.tmp", f"{dest_dir}/{gid}.sgf")

    # Clean up
    if sc is not None:
        for file in temp_files:
            try:
                os.remove(file)
            except OSError:
                pass


async def _saveSgf_async(
    gid: int,
    game: Game,
    sc: Optional[str],
    err: str,
    previous: Optional[asyncio.Task[None]],
) -> None:
    if previous is not None:
        try:
            await previous
        except asyncio.CancelledError:
            if not previous.cancelled():
                raise
            logger.warning("Previous SGF save was cancelled for game %s", gid)
        except Exception:
            logger.exception("Previous SGF save failed for game %s", gid)

    while True:
        snapshot = Game(
            game.w,
            game.b,
            game.last_move_start_time,
            game.white_remaining_time,
            game.black_remaining_time,
            game.white_rate,
            game.black_rate,
            list(game.moves),
            game.ctime,
        )
        await asyncio.to_thread(_saveSgf_sync, gid, snapshot, sc, err)
        # Requests arriving during the write reuse this task. Flush any moves
        # added since the snapshot before letting the task finish.
        if sc is not None or len(game.moves) == len(snapshot.moves):
            break


def saveSgf(
    gid: int, game: Game, sc: Optional[str], err: str
) -> Optional[asyncio.Task[None]]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _saveSgf_sync(gid, game, sc, err)
        return None

    previous = _sgf_save_tails.get(gid)
    if sc is None and previous is not None and not previous.done():
        return previous

    task = loop.create_task(_saveSgf_async(gid, game, sc, err, previous))
    _sgf_save_tasks.add(task)
    _sgf_save_tails[gid] = task

    def finish(done: asyncio.Task[None]) -> None:
        _sgf_save_tasks.discard(done)
        if _sgf_save_tails.get(gid) is done:
            del _sgf_save_tails[gid]
        try:
            done.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("SGF save failed for game %s", gid)

    task.add_done_callback(finish)
    return task


def _flush_pending_results() -> bool:
    while _pending_results:
        result = _pending_results[0]
        try:
            db.execute(
                """INSERT INTO games VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, "n" )""",
                result,
            )
            db.commit()
        except Exception:
            logger.exception("Failed to record completed game %s (%s); will retry", result[0], result[-1])
            try:
                db.rollback()
            except sqlite3.Error:
                logger.exception("Failed to roll back game %s", result[0])
            return False
        _pending_results.pop(0)
    return True


def gameover(gid: int, sc: str, err: str) -> None:
    global games
    global act
    global db
    global dbrec

    game = games[gid]
    logger.info(f"gameover: {gid} {game.w} {game.b} {sc} {err}")

    dte = game.ctime.strftime("%Y-%m-%d")
    tme = game.ctime.strftime("%Y-%m-%d %H:%M")
    wtu = cfg.level - game.white_remaining_time
    btu = cfg.level - game.black_remaining_time
    _pending_results.append(
        (gid, game.w, game.white_rate, game.b, game.black_rate, tme, wtu, btu, sc)
    )

    try:
        if game.w in act:
            nsend(game.w, f"gameover {dte} {sc} {err}")
            act[game.w].msg_state = "gameover"

        if game.b in act:
            nsend(game.b, f"gameover {dte} {sc} {err}")
            act[game.b].msg_state = "gameover"

        # send gameover announcements to viewing clients
        # ----------------------------------------------
        viewers.sendAll(f"gameover {gid} {sc} {wtu} {btu}")

        viewers.sendObservers(gid, f"update {gid} {sc}")
        viewers.removeObservers(gid)

    except Exception:
        logger.exception("Failed to announce completed game %s (%s)", gid, sc)
    finally:
        _flush_pending_results()
        # The optional archive must not prevent the main result from committing.
        if dbrec is not None:
            try:
                see, see2 = seeRecord(
                    game, sc, game.ctime.strftime("%Y-%m-%d"),
                    game.ctime.strftime("%Y-%m-%d %H:%M"),
                )
                dbrec.execute("INSERT INTO games VALUES(?, ?, ?)", (gid, see, see2))
                dbrec.commit()
            except Exception:
                logger.exception("Failed to archive completed game %s (%s)", gid, sc)
                try:
                    dbrec.rollback()
                except sqlite3.Error:
                    logger.exception("Failed to roll back archived game %s", gid)

        # Keep an SGF result even when a database write failed, and never leave
        # an orphan game blocking the next round when persistence fails.
        try:
            saveSgf(gid, game, sc, err)
        except Exception:
            logger.exception("Failed to save completed game %s (%s)", gid, sc)
        finally:
            gme.pop(gid, None)
            games.pop(gid, None)


def viewer_respond(sock: Client, data: str) -> None:

    global games
    global dbrec

    who = sock.id

    # If we can no longer read from sock, close it.
    # ---------------------------------------------
    if len(data) == 0:
        sock.close()
        logger.error(f"[{who}] disconnected")
        viewers.remove(who)
        return

    if data == "quit":
        sock.close()
        logger.info(f"viewer {who} quits")
        viewers.remove(who)
        return

    req, param = data.split(maxsplit=1)

    if req == "observe":
        gid = int(param)

        if gid in games:

            game = games[gid]

            w = f"{game.w}({game.white_rate})"
            b = f"{game.b}({game.black_rate})"

            logger.info(
                f"sending to viewer: game {gid} - - {cfg.boardsize} {cfg.komi} {w} {b} {cfg.level} ..."
            )

            msg = f"setup {gid} - - {cfg.boardsize} {cfg.komi} {w} {b} {cfg.level} {joinMoves(game.moves)}"
            sock.send(msg)

            viewers.addObserver(gid, who)
        else:
            if dbrec:
                rec = dbrec.execute(
                    "SELECT dta FROM games WHERE gid = ?", (gid,)
                ).fetchone()
                if rec:
                    dta = rec[0]
                    sock.send(f"setup {gid} {dta}")
                else:
                    sock.send(f"setup {gid} ?")
            else:
                sock.send(f"setup {gid} ?")


def player_respond(sock: Client, data: str) -> None:
    global act

    who = sock.id
    user = act[who]

    # If we can no longer read from sock, close it.
    # ---------------------------------------------
    if len(data) == 0:
        logger.error(f"[{who}] disconnected")

        sock.close()
        del act[who]
        return

    if data == "quit":
        return _handle_player_quit(sock, data)

    logger.debug(f"handle '{user.msg_state}' '{data}'")

    if user.msg_state == "protocol":
        return _handle_player_protocol(sock, data)
    if user.msg_state == "username":
        return _handle_player_username(sock, data)
    if user.msg_state == "password":
        return _handle_player_password(sock, data)
    if user.msg_state == "gameover":
        return _handle_player_gameover(sock, data)
    if user.msg_state == "genmove":
        return _handle_player_genmove(sock, data)
    if user.msg_state == "ok":
        logger.info(f"[{who}] made illegal respose in ok mode")


def _handle_player_quit(sock: Client, data: str) -> None:
    who = sock.id

    sock.close()
    logger.info(f"user {who} quits")
    del act[who]
    return


def _handle_player_protocol(sock: Client, data: str) -> None:
    global db
    global dbrec

    who = sock.id

    msg = data.strip()

    if msg[0:2] == "v1":
        del act[who]
        viewers.add(who, sock)

        # close down current handler, open a new handler
        # ----------------------------------------------

        logger.info(f"client: {data}")
        cc = db.execute("select count from clients where name = ?", (data,)).fetchone()
        # if  [string is integer -strict $cc]:
        if cc is not None:
            db.execute("update clients set count=count+1 where name = ?", (data,))
        else:
            db.execute("insert into clients values(?, 1)", (data,))
        db.commit()

        logger.info(f"[{who}] logged on as viewer")

        gid: int

        # send out information about a few previous games
        # -----------------------------------------------
        matchList: List[str] = []
        if dbrec:
            for gid, stuff in dbrec.execute(
                "select gid, dta from games where gid > (select max(gid) from games) - 40 order by gid"
            ):
                dte, tme, bs, kom, w, b, lev, *lst = stuff.split(" ")
                res = lst[-1]
                matchList.append(f"match {gid} {dte} {tme} {bs} {kom} {w} {b} {res}")

        # send out information about current games
        # ----------------------------------------
        for gid, rec in games.items():
            sw = f"{rec.w}({rec.white_rate})"
            sb = f"{rec.b}({rec.black_rate})"
            logger.info(
                f"sending to viewer: match {gid} - - {cfg.boardsize} {cfg.komi} {sw} {sb}"
            )
            matchList.append(f"match {gid} - - {cfg.boardsize} {cfg.komi} {sw} {sb} -")

        sock.send(*matchList)

        return

    if msg[0:2] == "e1":
        parameters = msg.split()
        logger.info(f"client: {data}")
        cc = db.execute("select count from clients where name = ?", (data,)).fetchone()
        # if  [string is integer -strict $cc] :
        if cc is not None:
            db.execute("update clients set count=count+1 where name = ?", (data,))
        else:
            db.execute("insert into clients values(?, 1)", (data,))
        db.commit()
        act[who].useAnalyze = "genmove_analyze" in parameters
        act[who].msg_state = "username"
        sock.send("username")
        return

    sock.send("Error: invalid response")
    del act[who]
    sock.close()
    return


def _handle_player_username(sock: Client, data: str) -> None:
    who = sock.id

    data = data.strip()
    err = valid_name(data)  # returns "" or an error message

    if err == "":
        user_name = data
    else:
        sock.send(f"Error: {err}")
        del act[who]
        sock.close()
        return

    sock.user_name = user_name

    act[who].msg_state = "password"
    sock.send("password")
    return


def _handle_player_password(sock: Client, data: str) -> None:
    global db

    uid = sock.id
    who = sock.user_name

    if who is None:
        sock.send("Error: no user_name")
        sock.close()
        del act[uid]
        return

    data = data.strip()
    ts = data.split(" ")
    if len(ts) == 1:
        pw = ts[0].strip()
        pw_new = None
    elif len(ts) == 2:
        pw = ts[0].strip()
        pw_new = ts[1].strip()
    elif len(ts) > 2:
        sock.send("Error: send <password> or <old_password new_password>")
        sock.close()
        del act[uid]
        return
    # loginTime = now_seconds()

    err = test_password(pw)

    if err != "":
        sock.send(f"Error: {err}")
        sock.close()
        del act[uid]
        return

    if pw_new is not None:
        err = test_password(pw_new)

        if err != "":
            sock.send(f"Error: {err}")
            sock.close()
            del act[uid]
            return

    cur = db.execute("SELECT pass, rating, K FROM password WHERE name = ?", (who,))
    res = cur.fetchone()

    if res is None:
        if is_admin(who):
            if cfg.hashPassword:
                passctx.dummy_verify()
            logger.warn(f"user {who} password hash doesn't match")
            sock.send("Error: Sorry, password doesn't match")
            sock.close()
            del act[uid]
            return
        logger.info(f"[{who}] new user")
        if cfg.hashPassword:
            pw_store = passctx.hash(pw)
        else:
            pw_store = pw
        db.execute(
            """INSERT INTO password VALUES(?, ?, 0, ?, ?, "2000-01-01 00:00")""",
            (
                who,
                pw_store,
                defaultRatingAverage,
                cfg.maxK,
            ),
        )
        db.commit()
        cmp_pw = pw_store
        rat = defaultRatingAverage
        k = cfg.maxK
        ratingOf[who] = strRate(rat, k)
    else:
        cmp_pw, rat, k = res
        ratingOf[who] = strRate(rat, k)

    # Verify password
    if cfg.hashPassword:
        if passctx.identify(cmp_pw):
            ok, new_hash = passctx.verify_and_update(pw, cmp_pw)
        else:
            ok = cmp_pw == pw
            new_hash = passctx.hash(pw)
        if not ok:
            logger.warn(f"user {who} password hash doesn't match")
            sock.send("Error: Sorry, password doesn't match")
            sock.close()
            del act[uid]
            return

        if new_hash:
            logger.warn(f"user {who} replace hash with new_hash")
            db.execute(
                "UPDATE password set pass=? WHERE name=?",
                (
                    new_hash,
                    who,
                ),
            )
            db.commit()
    else:
        if cmp_pw != pw:
            logger.error(f"user {who} password doesn't match")
            sock.send("Error: Sorry, password doesn't match")
            sock.close()
            del act[uid]
            return

    # Change password
    if pw_new is not None:
        logger.info(f"Change user {who}'s password")
        if cfg.hashPassword:
            pw_store = passctx.hash(pw_new)
        else:
            pw_store = pw_new

        db.execute(
            "UPDATE password SET pass=? WHERE name=?",
            (
                pw_store,
                who,
            ),
        )
        db.commit()

    def cleanup_old_connection(who: str, users: Dict[str, ActiveUser]) -> None:
        if who in users:
            # cleanup old connection
            xsoc = users[who].sock
            xsoc.send("info another login is being attempted using this user name")
            xsoc.close()
            logger.error(f"Error: user {who} apparently lost old connection")
            del users[who]

    # Handle user who already logged on
    cleanup_old_connection(who, act)
    cleanup_old_connection(who, admin)

    sock.id = who
    client = act[uid]
    del act[uid]

    if is_admin(who):
        sock.send("ok")

        admin[who] = ActiveUser(sock, msg_state="waiting")
        logger.info(f"[{who}] logged on as admin")
        return

    act[who] = ActiveUser(sock, msg_state="waiting", gid=0, rating=rat, k=k)
    act[who].useAnalyze = client.useAnalyze
    logger.info(f"[{who}] logged on analyze: {act[who].useAnalyze}")

    logger.info(f"is {who} currently playing a game?")

    # determine if there are any games pending
    # ----------------------------------------
    for gid, inf in games.items():

        logger.info(f"testing {gid} {inf.w} {inf.b}")

        # is this player involved in a game?
        # ----------------------------------
        if inf.w == who or inf.b == who:
            logger.info("YES!")
            wr = ratingOf[inf.w]
            br = ratingOf[inf.b]

            msg_out = f"setup {gid} {cfg.boardsize} {cfg.komi} {cfg.level} {inf.w}({wr}) {inf.b}({br}) {joinMoves(inf.moves)}"
            logger.info(msg_out)

            # determine who's turn to play
            # ----------------------------
            ply = len(inf.moves)
            if ply & 1:
                ctm = inf.w
            else:
                ctm = inf.b

            # catch up the game
            # ------------------
            sock.send(msg_out)

            act[who].msg_state = "ok"
            act[who].gid = gid

            if not inf.started:
                return  # The scheduled startup owns the first genmove and clock.

            # determine if we need to send out a genmove command
            # --------------------------------------------------
            if ctm == who:
                if ply & 1:
                    # tr = inf.wrt
                    ct = now_milliseconds()
                    tl = inf.white_remaining_time - (ct - inf.last_move_start_time)
                    sock.send(f"genmove w {tl}")
                    act[who].msg_state = "genmove"
                    return
                else:
                    # tr = inf.black_remaining_time
                    ct = now_milliseconds()
                    tl = inf.black_remaining_time - (ct - inf.last_move_start_time)
                    sock.send(f"genmove b {tl}")
                    act[who].msg_state = "genmove"
                    return


def _handle_player_gameover(sock: Client, data: str) -> None:
    who = sock.id

    msg = data.strip()
    # log "msg recieved from $who is $msg"

    if msg == "ready":
        act[who].msg_state = "waiting"
        act[who].gid = 0
        return
    else:
        act[who].msg_state = "gameover"

    logger.info(f"[{who}] gave improper response to gameover: {msg}")


def _handle_player_genmove(sock: Client, data: str) -> None:
    who = sock.id

    ct = now_milliseconds()
    act[who].msg_state = "ok"  # passive state - not expecting a response

    # does game still exist?
    # ----------------------
    gid = act[who].gid

    # put program in wait state if it has already completed
    # -----------------------------------------------------
    if gid not in games:
        act[who].msg_state = "waiting"
        return

    ctm = gme[gid].colorToMove()  # who's turn to move?
    maybe = ["W+", "B+"][ctm & 1]  # opponent wins if there is an error

    mv = data.strip()
    analysis = None
    if act[who].useAnalyze:
        # parse and validate analyze info
        tokens = mv.split(None, 1)
        mv = tokens[0]
        if len(tokens) > 1:
            #    analysis = re.sub("[^- 0-9a-zA-Z._-]", "", tokens[1])
            try:
                info = json.loads(tokens[1])
                analysis = json.dumps(info, indent=None, separators=(",", ":"))
                if not isinstance(info, dict):
                    logger.info(f"Ignore bad analysis from {who}, '{tokens[1]}'")
                    analysis = None
            except:
                logger.info(f"Bad analysis from {who}, '{tokens[1]}'")
    over = ""

    game = games[gid]
    wrt = game.white_remaining_time
    brt = game.black_remaining_time

    # make time calc, determine if game over for any reason
    # -----------------------------------------------------

    tt = ct - game.last_move_start_time - leeway  # fudge an extra moment

    if tt < 0:
        tt = 0

    if ctm & 1:
        wrt = wrt - tt
        games[gid].white_remaining_time = wrt
        if wrt < 0:
            over = "B+Time"
            gameover(gid, over, "")
            return
    else:
        brt = brt - tt
        games[gid].black_remaining_time = brt
        if brt < 0:
            over = "W+Time"
            gameover(gid, over, "")
            return

    def add_move(mv: str):
        if ctm & 1:
            game.moves.append((mv, wrt, analysis))
        else:
            game.moves.append((mv, brt, analysis))

    if mv.lower() == "resign":
        err = 0
        over = maybe
        over += "Resign"
        if game.w == who:
            #  nsend $b "play w $mv $wrt"
            vmsg = f"{mv} {wrt}"
        else:
            # nsend $w "play b $mv $brt"
            vmsg = f"{mv} {brt}"
        viewers.sendObservers(gid, f"update {gid} {vmsg}")
        add_move("resign")
        gameover(gid, over, "Resignation")
        return
    else:
        err = gme[gid].make(mv)

    if err < 0:
        xerr = err * -1
        over = maybe
        over += "Illegal"
        add_move("pass")
        gameover(gid, over, f"Illegal move error:{ERR_MSG[xerr]} move:{mv}")
        return

    # record the moves and times
    # --------------------------
    add_move(mv)

    if game.w == who:
        nsend(game.b, f"play w {mv} {wrt}")
        vmsg = f"{mv} {wrt}"
    else:
        nsend(game.w, f"play b {mv} {brt}")
        vmsg = f"{mv} {brt}"

    viewers.sendObservers(gid, f"update {gid} {vmsg}")

    if (
        cfg.moveIntervalBetweenSave > 0
        and len(game.moves) % cfg.moveIntervalBetweenSave == 0
    ):
        saveSgf(gid, games[gid], None, "")

    # game over due to natural causes?
    # --------------------------------
    if gme[gid].twopass():
        sc: float = gme[gid].ttScore()
        sc = sc - cfg.komi
        if sc < 0.0:
            sc = -sc
            over = f"W+{sc}"
            gameover(gid, over, "")
            return
        elif sc > 0.0:
            over = f"B+{sc}"
            gameover(gid, over, "")
            return
        else:
            over = "Draw"
            gameover(gid, over, "")
            return

    # game still in progress, start clock and send genmove
    # -----------------------------------------------------
    if game.w == who:
        if game.b in act:
            act[game.b].msg_state = "genmove"
            nsend(game.b, f"genmove b {brt}")
        games[gid].last_move_start_time = now_milliseconds()
    else:
        if game.w in act:
            act[game.w].msg_state = "genmove"
            nsend(game.w, f"genmove w {wrt}")
        games[gid].last_move_start_time = now_milliseconds()


# --------------------------------------------------------
#  Handle admin client
#
def admin_respond(sock: Client, data: str) -> None:
    who = sock.id
    user = admin[who]

    # If we can no longer read from sock, close it.
    # ---------------------------------------------
    if len(data) == 0 or user is None:
        logger.error(f"[{who}] disconnected")

        sock.close()
        del admin[who]
        return

    logger.debug(f"handle '{user.msg_state}' '{data}'")

    if user.msg_state == "waiting":
        try:
            _handle_admin_waiting(sock, data)
        except Exception:
            logger.error(f"Error admin command {data.strip()}")
            logger.error(traceback.format_exc())
        return

    logger.info(f"[{who}] made illegal respose in ok mode")


def _handle_admin_waiting(sock: Client, data: str) -> None:
    msg = data.strip()
    tokens = msg.split()
    command = tokens[0]

    if command == "quit":
        _admin_command_quit(sock, tokens)
        return

    if command == "who":
        _admin_command_who(sock, tokens)
        return

    if command == "games":
        _admin_command_games(sock, tokens)
        return

    if command == "match":
        _admin_command_match(sock, tokens)
        return

    if command == "abort":
        _admin_command_abort(sock, tokens)
        return

    sock.send("unknown command")


def _admin_command_quit(sock: Client, tokens: List[str]) -> None:
    who = sock.id

    logger.info("admin quits")
    sock.send("Quit")
    sock.close()
    del admin[who]


def _admin_command_who(sock: Client, tokens: List[str]) -> None:
    activeList: List[str] = []

    for name, v in act.items():
        activeList.append(f"{name} {v.msg_state} {v.gid} {v.rating} {v.k}")

    sock.send(*activeList)


def _admin_command_games(sock: Client, tokens: List[str]) -> None:
    global dbrec
    global cfg

    matchList: List[str] = []
    if dbrec:
        for gid, stuff in dbrec.execute(
            "select gid, dta from games where gid > (select max(gid) from games) - 40 order by gid"
        ):
            dte, tme, bs, kom, w, b, lev, *lst = stuff.split(" ")
            res = lst[-1]
            matchList.append(f"match {gid} {dte} {tme} {bs} {kom} {w} {b} - - - {res}")

    for gid, rec in games.items():
        sw = f"{rec.w}({rec.white_rate})"
        sb = f"{rec.b}({rec.black_rate})"
        tw = f"{rec.white_remaining_time}"
        tb = f"{rec.black_remaining_time}"
        moves = f"{len(rec.moves)}"
        logger.info(
            f"sending to viewer: match {gid} - - {cfg.boardsize} {cfg.komi} {sw} {sb} {tw} {tb} {moves}"
        )
        matchList.append(
            f"match {gid} - - {cfg.boardsize} {cfg.komi} {sw} {sb} {tw} {tb} {moves} -"
        )

    sock.send(*matchList)


def _admin_command_match(sock: Client, tokens: List[str]) -> None:
    if len(tokens) < 3:
        sock.send(
            "match <white> <black> [<white_remaining_time sec>]  [<black_remaining_time sec>] [<game id>] [<resume position>]"
        )
        return
    wp = tokens[1]
    bp = tokens[2]

    logger.info(f"Match {wp} {bp}")

    if wp == bp:
        sock.send(f"same player {wp} {bp}")
        return

    if wp not in act:
        sock.send(f"no login player {wp}")
        return
    if act[wp].msg_state != "waiting":
        sock.send(f"player is not waiting {wp} {act[wp].msg_state}")
        return
    if bp not in act:
        sock.send(f"player is not waiting {bp} {act[bp].msg_state}")
        return
    if act[bp].msg_state != "waiting":
        sock.send(f"no waiting {bp}")
        return

    wt: Optional[int] = None
    bt: Optional[int] = None
    if len(tokens) >= 4:
        try:
            wt = int(tokens[3]) * 1000
            if wt <= 0:
                wt = None
        except:
            sock.send("bad time")
            return
    else:
        wt = None

    if len(tokens) >= 5:
        try:
            bt = int(tokens[4]) * 1000
            if bt <= 0:
                bt = None
        except:
            sock.send("bad time")
            return
    else:
        bt = None

    if len(tokens) >= 6:
        try:
            id = int(tokens[5])
            moves = load_game_moves(id)
            # -> Optional[List[Tuple[str, int, Optional[str]]]]:
        except:
            sock.send("bad game")
            return
        if moves is None:
            sock.send("no game")
            return
    else:
        moves = None

    if len(tokens) >= 7:
        try:
            length = int(tokens[6])
        except:
            sock.send("bad game length")
            return
        if moves is None:
            sock.send(f"bad game length {length}/None")
            return
        if length <= 0 or length >= len(moves):
            sock.send(f"bad game length {length}/{len(moves)}")
            return
        else:
            moves = moves[0:length]

    # Creage game
    ctme = datetime.datetime.now(datetime.timezone.utc)
    gid = init_game(
        ctme,
        wp,
        bp,
        wt,
        bt,
        moves,
    )

    # Start game
    rec = games[gid]
    logger.info(f"match-> {rec.w}({rating(rec.w)})   {rec.b}({rating(rec.b)})")
    start_game(rec)

    write_web_data_file(ctme)
    sock.send(f"match {rec.w}({rating(rec.w)}) {rec.b}({rating(rec.b)})")


def _admin_command_abort(sock: Client, tokens: List[str]) -> None:
    if len(tokens) < 2:
        sock.send("abort <game id> [<result>]")
        return
    gid = int(tokens[1])

    over = "Abort"
    if len(tokens) >= 3:
        over = tokens[2]

    logger.info(f"Abort {gid}")

    if gid not in games:
        sock.send("No game")
        return

    game = games[gid]
    gameover(gid, over, "")

    sock.send(f"aborted {gid} {game.w} {game.b}")


def load_game_moves(gid: int) -> Optional[List[Tuple[str, int, Optional[str]]]]:
    if gid in games:
        logger.info(f"Resume game. Use game on memory {gid}")
        game = games[gid]
        return game.moves
    else:
        if dbrec:
            logger.info(f"Resume game. Use game in dbrec games {gid}")
            rec = dbrec.execute(
                "SELECT gid, dta FROM games WHERE gid = ?", (gid,)
            ).fetchone()
            if rec:
                dta = rec[1].split(" ")
                tokens = dta[7:]
                tokens.pop()
                logger.info(f"restart_moves {gid} length:{len(tokens)}")
                moves: List[Tuple[str, int, Optional[str]]] = []
                for i in range(len(tokens) // 2):
                    m = tokens[i * 2 + 0]
                    t = int(tokens[i * 2 + 1])
                    moves.append((m, t, None))
                return moves
            else:
                logger.info(f"Resume game. No game in dbrec games {gid}")
        return None


async def accept_connection(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:

    address = writer.get_extra_info("peername")

    logger.info(f"Connection from {address}")

    # def accept_connection(sock: socket.socket) -> Client:
    global act
    global sid

    # create a default id till we get user name
    # -----------------------------------------
    who = str(sid)
    sid += 1

    client = Client(reader, writer, who)

    act[who] = ActiveUser(client, "protocol", 0, cfg.defaultRating, cfg.maxK)

    readTask = asyncio.create_task(client.readTask())
    writeTask = asyncio.create_task(client.writeTask())
    handleTask = asyncio.create_task(handle_client(client))

    tasks = [readTask, writeTask, handleTask]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        logger.debug(
            f"client ended: {who} cleanup done:{len(done)} pending:{len(pending)}"
        )
        if handleTask in done and writeTask in pending:
            # Protocol errors can queue a final message immediately before
            # closing. Give the writer a bounded chance to deliver it.
            readTask.cancel()
            client.close()
            try:
                await asyncio.wait_for(writeTask, CONNECTION_CLOSE_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                logger.info("Timed out flushing connection: %s", who)
    finally:
        client.alive = False
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if not writer.is_closing():
            writer.close()

    logger.info(f"disconnected: {who}")


async def handle_client(client: Client) -> None:

    who = client.id
    loop = asyncio.get_running_loop()
    login_deadline = loop.time() + LOGIN_TIMEOUT_SECONDS

    client.send("protocol genmove_analyze")

    try:
        while client.alive:
            user = act.get(client.id)
            if (
                user is not None
                and user.sock is client
                and user.msg_state in ("protocol", "username", "password")
            ):
                try:
                    line = await asyncio.wait_for(
                        client.readLine(), max(0.0, login_deadline - loop.time())
                    )
                except asyncio.TimeoutError:
                    logger.info("Login timeout: %s", who)
                    break
            else:
                line = await client.readLine()

            logger.debug(f"got new line: {who}/{client.id} {line}")

            if who in viewers.vact:
                logger.debug(f"handle viewer {who}: {line}")
                viewer_respond(client, line)
            elif is_admin(client.id):
                logger.debug(f"handle admin {who}: {line}")
                admin_respond(client, line)
            else:
                logger.debug(f"handle player {who}: {line}")
                player_respond(client, line)
    except asyncio.CancelledError:
        logger.debug(f"cancelled: {who}")
    except:
        logger.error(f"Unexpected Error: {who}")
        logger.error(traceback.format_exc())
        logger.error(traceback.format_stack())

    if client.id in act and act[client.id].sock is client:
        del act[client.id]


# --------------------------------------------------------
#  Estimate how much time left in current round in seconds
#
#  We will do it the "hard" way because of the forgiveness
#  factor given to each move can create inaccuracies.  The
#  easy way is to to take  round_start_time - (level * 2)
# ---------------------------------------------------------
def estimateRoundTimeLeft() -> int:
    global games

    wctl = 0  # worst case time left
    mtme = now_milliseconds()

    for v in games.values():
        tr = (
            v.white_remaining_time
            + v.black_remaining_time
            - (mtme - v.last_move_start_time if v.started else 0)
        )
        if tr > wctl:
            wctl = tr

    return wctl // 1000


#  -----------------------------------------------------------
#  schedule_game
#
#  1. Determine if any games are complete due to time forfeit
#  2. complete and record those games
#  3. If NO games are left, schedule a new round
#  4. set up event loop for next cycle
#  -----------------------------------------------------------

last_game_count = -1


def schedule_games() -> None:

    global SKIP
    global act
    global games
    global last_game_count
    global workdir
    global leeway
    global last_est
    global gme
    global db
    global dbrec

    # determine if all games are complete
    # -----------------------------------
    ct = now_milliseconds()

    count = 0  # number of active games

    for gid in list(games.keys()):
        rec = games[gid]

        if rec.w not in act:
            logger.warning(f"Disconnected player:{rec.w} game:{gid}")
        if rec.b not in act:
            logger.warning(f"Disconnected player:{rec.b} game:{gid}")

        if not rec.started:
            if ct - rec.last_move_start_time > schedule_games_interval * 2 * 1000:
                logger.warning("Game %s has not started; retrying startup", gid)
                try:
                    start_game(rec)
                except Exception:
                    logger.exception("Failed to recover startup for game %s", gid)
            count += 1
            continue

        ctm = gme[gid].colorToMove()

        if ctm & 1:
            tr = rec.white_remaining_time
            tu = ct - rec.last_move_start_time - leeway
            if tu < 0:
                tu = 0
            time_left = tr - tu
            if time_left < 0:
                games[gid].white_remaining_time = time_left
                gameover(gid, "B+Time", "")
        else:
            tr = rec.black_remaining_time
            tu = ct - rec.last_move_start_time - leeway
            if tu < 0:
                tu = 0
            time_left = tr - tu
            if time_left < 0:
                games[gid].black_remaining_time = time_left
                gameover(gid, "W+Time", "")

        # Warns about potentially problematic matches
        if ct - rec.last_move_start_time > schedule_games_interval * 2 * 1000:
            sw = f"{rec.w}({rec.white_rate})"
            sb = f"{rec.b}({rec.black_rate})"
            logger.warn(
                f"Match {gid} {sw} {sb} last move is {(ct - rec.last_move_start_time) // 1000} seconds ago"
            )

        count += 1

    if count != last_game_count:
        logger.info(f"Games in progress: {count}")
        last_game_count = count

    # send progress message
    # ---------------------
    if True:
        est = estimateRoundTimeLeft()
        estMin = est // 60
        estSec = est % 60

        curTime = now_seconds()
        if curTime - last_est > 60:
            if cfg.matchMode == MatchMode.AUTO and est > 2:
                infoMsg("Maximum time until next round: %02d:%02d" % (estMin, estSec))
            else:
                dt_now = datetime.datetime.now()
                infoMsg(
                    "Next round will start soon: %02d:%02d"
                    % (dt_now.hour, dt_now.minute)
                )
            last_est = curTime

    # should we begin another round of scheduling?
    # --------------------------------------------
    if count > 0:
        ctme = datetime.datetime.now(datetime.timezone.utc)
        write_web_data_file(ctme)
    else:
        # Never rate or start another round while completed results are missing.
        # Retry separately from gameover so clocks and notifications run once.
        if not _flush_pending_results():
            return
        logger.info("Batch rating")
        batchRate()

        # handle bad users file
        global badUsers

        badUsers = []
        if os.path.exists(cfg.badUsersFile):
            with open(cfg.badUsersFile, "r") as f:
                badUsers = f.read().splitlines()
            logger.info(f"sizeof bad_users: {len(badUsers)}")
        else:
            logger.info("bad_users_file is not found.")

        for name, v in list(act.items()):
            if v.msg_state == "waiting":
                if name in badUsers:
                    logger.info(f"found bad user {name}. kick.")
                    del act[name]
                    v.sock.close()

        # match games & write file
        ctme = datetime.datetime.now(datetime.timezone.utc)

        if os.path.exists(cfg.killFile):
            if _sgf_save_tasks:
                logger.info("Waiting for pending SGF saves before shutdown")
                return

            write_web_data_file(ctme)

            db.commit()
            db.close()

            if dbrec:
                dbrec.commit()
                dbrec.close()

            logger.info("KILL FILE FOUND - EXIT CGOS")
            sys.exit(0)

        if cfg.matchMode == MatchMode.AUTO:
            match_games(ctme)

        write_web_data_file(ctme)


def write_web_data_file(ctme: datetime.datetime) -> None:

    global SKIP
    global act
    global games
    global last_game_count
    global workdir
    global leeway
    global last_est
    global gme
    global db

    tmpf = os.path.join(workdir, "dta.cgos.tmp")
    with open(tmpf, "w") as wd:
        wd.write(ctme.strftime("%Y-%m-%d %H:%M:%S") + "\n")

        # prepare lookup of all players who have played within last 6 months
        # ------------------------------------------------------------------
        atme = ctme - datetime.timedelta(seconds=86400 * 190)
        lutme = atme.strftime("%Y-%m-%d %H:%M:%S")
        for nme, gms, rat, k, lg in db.execute(
            "SELECT name, games, rating, K, last_game FROM password WHERE last_game >= ?",
            (lutme,),
        ):
            wd.write(f"u {nme} {gms} {strRate(rat, k)} {lg}\n")

        # recently completed games
        # ------------------------
        atme = ctme - datetime.timedelta(seconds=3600 * 4)  # get 4 hours worth of games
        lutme = atme.strftime("%Y-%m-%d %H:%M:%S")
        for (gid, w, wr, b, br, dte, wtu, btu, res,) in db.execute(
            "SELECT gid, w, wr, b, br, dte, wtu, btu, res FROM games WHERE dte >= ?",
            (lutme,),
        ):
            wd.write(f"g {gid} {w} {wr} {b} {br} {dte} {wtu} {btu} {res}\n")

        # ongoing games
        ct = now_milliseconds()
        tmeSch = now_string()
        for gid, rec in games.items():
            # "s" dte tme gid w b x wtl btl wr br wconnected bconnected lastmove
            wconnected = 1 if rec.w in act else 0
            bconnected = 1 if rec.b in act else 0
            lastmove = ct - rec.last_move_start_time

            wd.write(
                f"s {tmeSch} {gid} {rec.w} {rec.b} {rec.last_move_start_time}"
                + f" {rec.white_remaining_time} {rec.black_remaining_time} {rec.white_rate} {rec.black_rate}"
                + f" {wconnected} {bconnected} {lastmove}\n"
            )

    os.replace(tmpf, cfg.web_data_file)
    shutil.copy(cfg.web_data_file, cfg.htmlDir)


def init_game(
    ctme: datetime.datetime,
    wp: str,
    bp: str,
    white_remaining_time: Optional[int] = None,
    black_remaining_time: Optional[int] = None,
    moves: Optional[List[Tuple[str, int, Optional[str]]]] = None,
) -> int:

    if white_remaining_time is None:
        white_remaining_time = cfg.level
    if black_remaining_time is None:
        black_remaining_time = cfg.level
    if moves is None:
        moves = []

    # Reserve the ID before publishing any game or player state. A failed
    # commit must leave players waiting and must not allow ID reuse.
    with db:
        gid = db.execute("SELECT gid FROM gameid WHERE ROWID=1").fetchone()[0]
        db.execute("UPDATE gameid set gid=gid+1 WHERE ROWID=1")

    rule = Rule(cfg.koRule)
    gme[gid] = GoGame(cfg.boardsize, rule)

    for mv, _, _ in moves:
        err = gme[gid].make(mv)
        if err < 0:
            xerr = err * -1
            logger.error(f"Bad game move {gid} {ERR_MSG[xerr]}")
            return 0

    wr = ratingOf[wp]
    br = ratingOf[bp]

    game = Game(
        wp, bp, now_milliseconds(), white_remaining_time, black_remaining_time,
        wr, br, moves, ctme,
    )
    games[gid] = game
    act[wp].gid = gid
    act[wp].msg_state = "ok"
    act[bp].gid = gid
    act[bp].msg_state = "ok"
    msg_out = (
        f"setup {gid} {cfg.boardsize} {cfg.komi} {cfg.level} {wp}({wr}) {bp}({br})"
    )
    if len(game.moves) > 0:
        # catch up the game
        msg_out += f"  {joinMoves(game.moves)}"
    logger.info(msg_out)
    nsend(wp, msg_out)
    nsend(bp, msg_out)

    vmsg = f"match {gid} - - {cfg.boardsize} {cfg.komi} {wp}({wr}) {bp}({br}) -"
    viewers.sendAll(vmsg)

    if cfg.moveIntervalBetweenSave > 0:
        saveSgf(gid, games[gid], None, "")

    logger.info(f"starting {wp} {wr} {bp} {br}")

    return gid


def start_game(game: Game) -> None:
    if game.started:
        return
    game.started = True
    ct = now_milliseconds()
    game.last_move_start_time = ct

    # determine who's turn to play
    # ----------------------------
    ply = len(game.moves)
    if ply & 1:
        ctm = game.w
        c = "w"
        tl = game.white_remaining_time - (ct - game.last_move_start_time)
    else:
        ctm = game.b
        c = "b"
        tl = game.black_remaining_time - (ct - game.last_move_start_time)

    nsend(ctm, f"genmove {c} {tl}")
    if ctm in act:
        act[ctm].msg_state = "genmove"
    else:
        logger.warning("Starting game with disconnected player: %s", ctm)


async def _start_scheduled_games(gids: List[int]) -> None:
    await asyncio.sleep(3.0)

    view_count = len(viewers.vact)
    logger.info(f"Active viewers: {view_count}")

    # gentlemen, start your clocks!
    # -------------------------------------
    # [clock format [seconds] -format "%Y-%m-%d %H:%M:%S" -timezone :UTC]
    for gid in gids:
        rec = games.get(gid)
        if rec is None:
            continue  # The game may have ended during the setup delay.
        try:
            logger.info(f"match-> {rec.w}({rec.white_rate})   {rec.b}({rec.black_rate})")
            start_game(rec)
        except Exception:
            logger.exception("Failed to start scheduled game %s", gid)


def _schedule_scheduled_games(gids: List[int]) -> None:
    if not gids:
        return
    task = asyncio.create_task(_start_scheduled_games(gids))
    _scheduled_game_tasks.add(task)

    def finish(done: asyncio.Task[None]) -> None:
        _scheduled_game_tasks.discard(done)
        try:
            done.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Scheduled game startup failed")

    task.add_done_callback(finish)


def match_games(ctme: datetime.datetime) -> None:
    global SKIP
    global act
    global games
    global gme
    global db

    RANGE = 500.0  # minmum elo range allowed

    # dynamically computer ELO RANGE
    # ------------------------------
    lst: List[Tuple[str, float]] = []
    r_sum = 0.0

    for name, v in act.items():
        # sock, state, gid, rating = v

        if v.msg_state == "waiting":
            r = v.rating
            lst.append((name, r))
            r_sum += r

    lst.sort(key=lambda e: -e[1])
    max_interval = 0.0

    ll = len(lst)
    e = ll - SKIP

    global defaultRatingAverage
    if ll > 0:
        defaultRatingAverage = r_sum / ll
        logger.info(f"defaultRatingAverage: {defaultRatingAverage}  : playes {ll}")
    else:
        defaultRatingAverage = cfg.defaultRating

    for i in range(e):
        cr = lst[i][1]
        nr = lst[i + SKIP][1]

        diff = cr - nr

        if diff > max_interval:
            max_interval = diff

    # cover the case where there are very few players
    # -----------------------------------------------
    if e <= 0:
        max_interval = 2000.0

    logger.info(f"maximum skip elo: {max_interval}")
    max_interval = max_interval * 1.50

    if max_interval > RANGE:
        RANGE = max_interval

    logger.info(f"ELO permutation factor to be used: {RANGE}")

    # now permute the players up to RANGE amount
    # ------------------------------------------
    lst = []

    for name, v in act.items():
        # sock, state, gid, rating = v

        if v.msg_state == "waiting":
            r = v.rating + RANGE * random.random()
            lst.append((name, r))

    lst.sort(key=lambda e: -e[1])

    if len(lst) > 1:

        logger.info(f"will schedule: {len(lst)} players")

        anchors = getAnchors()

        new_gids: List[int] = []
        lst_pairs = iter(lst)
        try:
            for aa, bb in zip(lst_pairs, lst_pairs):

                if bb is None:
                    continue

                # set up white and black players
                # ------------------------------
                wp = aa[0]  # actual player names
                bp = bb[0]  # actual player names

                # delte anchor vs anchor
                if aa in anchors and bb in anchors:
                    r = random.random()
                    if r > cfg.anchor_match_rate:
                        logger.info(f"delete this match. {wp}, {bp}, r={r}")
                        continue

                wco = db.execute(
                    "SELECT count(*) FROM games WHERE w==? AND b==?", (wp, bp)
                ).fetchone()[0]
                bco = db.execute(
                    "SELECT count(*) FROM games WHERE w==? AND b==?", (bp, wp)
                ).fetchone()[0]

                # swap white and black if black has not been played as many times
                if bco < wco:
                    bp, wp = wp, bp

                gid = init_game(ctme, wp, bp)
                if gid > 0:
                    new_gids.append(gid)
        finally:
            # A later pairing failure must not strand games already published.
            _schedule_scheduled_games(new_gids)


async def schedule_games_task() -> None:

    # after 45000ms schedule_games
    await asyncio.sleep(45.0)

    n = 0
    while True:
        try:
            schedule_games()

            if n % 4 == 0:
                infoMsg(f"Games in progress: {last_game_count} Players:{len(act)}")
                n = 0
            n += 1
        except Exception as e:
            logger.error(f"Error while scheduling game {str(e)}")
            logger.error(traceback.format_exc())

        # every 15 seconds
        await asyncio.sleep(schedule_games_interval)


last_est = now_seconds()


async def server_main() -> None:
    server = await asyncio.start_server(accept_connection, "", cfg.portNumber)

    addrs = ", ".join(str(sock.getsockname()) for sock in server.sockets)
    logger.info(f"Serving on {addrs}")

    # Create a game scheduling event
    # ------------------------------
    task = asyncio.create_task(schedule_games_task())

    async with server:
        await server.serve_forever()

    task.cancel()


def runServer() -> None:
    global cfg
    global leeway
    global workdir
    global defaultRatingAverage
    global passctx

    # READ the configuration file
    # ---------------------------
    if len(sys.argv) < 2:
        print("Must specify a configuration file.")
        sys.exit(1)
    else:
        cfg = Configs()
        cfg.load(sys.argv[1])
        leeway = int(cfg.timeGift * 1000.0)

        defaultRatingAverage = cfg.defaultRating

        if cfg.hashPassword:
            passctx = CryptContext()
            passctx.load_path(sys.argv[1])

        tme = now_string()

        logger.info(f'"{cfg.serverName}" up and running at {tme} GMT')

    # remove any existing kill file
    # -----------------------------
    if os.path.exists(cfg.killFile):
        os.remove(cfg.killFile)

    workdir = os.path.dirname(cfg.web_data_file)
    logger.info(f"datafile:'{cfg.web_data_file}' -> workdir:'{workdir}'")

    # make GameDir directory if it doesn't exist
    # -------------------------------------------
    try:
        os.makedirs(cfg.sgfDir, exist_ok=True)
    except:
        logger.error(f"error making sgfDir: {cfg.sgfDir}")
        sys.exit(1)

    os.makedirs(cfg.htmlDir, exist_ok=True)

    # make databale directory
    def create_parent_dir(file: str) -> None:
        dir = os.path.dirname(file)
        if not os.path.exists(dir):
            os.makedirs(os.path.dirname(dir))

    if cfg.game_archive_database is not None:
        create_parent_dir(cfg.game_archive_database)
    create_parent_dir(cfg.database_state_file)

    initDatabase()
    openDatabase()

    asyncio.run(server_main())
