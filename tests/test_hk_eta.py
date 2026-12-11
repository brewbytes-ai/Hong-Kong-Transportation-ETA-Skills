"""Offline tests for skills/hk-transit-eta/scripts/hk_eta_core.py (no network: HTTP is mocked).

Run:  python3 -m unittest discover -s tests -v
Live smoke test (hits the real APIs):  HK_ETA_LIVE=1 python3 -m unittest discover -s tests -k TestLive -v
"""

import contextlib
import gzip
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skills", "hk-transit-eta", "scripts", "hk_eta.py")  # the CLI launcher
CORE = os.path.join(ROOT, "skills", "hk-transit-eta", "scripts", "hk_eta_core.py")

os.environ["HK_ETA_NO_AUTO_REFRESH"] = "1"
spec = importlib.util.spec_from_file_location("hk_eta_core", CORE)
hk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hk)

NOW = datetime(2026, 12, 11, 11, 0, 0, tzinfo=hk.HKT)


def iso(minutes):
    return (NOW + timedelta(minutes=minutes)).isoformat()


# ----------------------------------------------------------------- fixture data
# KMB 1A: O  A(S1) -> B(S2) -> C(S3)          service type 1
#         I  C(S4) -> B(S5) -> A(S6)          service type 1
#         O  A(S1) -> B(S2)                   service type 2 (short working)
KMB_ROUTES = {"data": [
    {"route": "1A", "bound": "O", "service_type": "1", "orig_en": "CHUK YUEN", "orig_tc": "竹園", "orig_sc": "竹园",
     "dest_en": "STAR FERRY", "dest_tc": "尖沙咀碼頭", "dest_sc": "尖沙咀码头"},
    {"route": "1A", "bound": "I", "service_type": "1", "orig_en": "STAR FERRY", "orig_tc": "尖沙咀碼頭",
     "orig_sc": "尖沙咀码头", "dest_en": "CHUK YUEN", "dest_tc": "竹園", "dest_sc": "竹园"},
    {"route": "1A", "bound": "O", "service_type": "2", "orig_en": "CHUK YUEN", "orig_tc": "竹園", "orig_sc": "竹园",
     "dest_en": "MONG KOK", "dest_tc": "旺角", "dest_sc": "旺角"},
    # joint KMB/Citybus route; KMB's bound O is Citybus's inbound (as on the real 101), and the destination is
    # worded differently ("kwun tong" matches only Citybus's name, like "ma on shan" on the real 680)
    {"route": "101", "bound": "O", "service_type": "1", "orig_en": "YUE MAN SQUARE", "orig_tc": "觀塘(裕民坊)",
     "orig_sc": "观塘(裕民坊)", "dest_en": "KENNEDY TOWN", "dest_tc": "堅尼地城", "dest_sc": "坚尼地城"},
    {"route": "101", "bound": "I", "service_type": "1", "orig_en": "KENNEDY TOWN", "orig_tc": "堅尼地城",
     "orig_sc": "坚尼地城", "dest_en": "YUE MAN SQUARE", "dest_tc": "觀塘(裕民坊)", "dest_sc": "观塘(裕民坊)"},
]}
KMB_STOPS = {"data": [
    {"stop": "S1", "name_en": "CHUK YUEN ESTATE BUS TERMINUS", "name_tc": "竹園邨總站", "name_sc": "竹园邨总站",
     "lat": "22.3454", "long": "114.1926"},
    {"stop": "S2", "name_en": "NELSON STREET MONG KOK", "name_tc": "旺角奶路臣街", "name_sc": "旺角奶路臣街",
     "lat": "22.3190", "long": "114.1690"},
    {"stop": "S3", "name_en": "STAR FERRY", "name_tc": "尖沙咀碼頭", "name_sc": "尖沙咀码头",
     "lat": "22.2940", "long": "114.1690"},
    {"stop": "S4", "name_en": "STAR FERRY", "name_tc": "尖沙咀碼頭", "name_sc": "尖沙咀码头",
     "lat": "22.2941", "long": "114.1691"},
    {"stop": "S5", "name_en": "NELSON STREET MONG KOK", "name_tc": "旺角奶路臣街", "name_sc": "旺角奶路臣街",
     "lat": "22.3191", "long": "114.1691"},
    {"stop": "S6", "name_en": "CHUK YUEN ESTATE BUS TERMINUS", "name_tc": "竹園邨總站", "name_sc": "竹园邨总站",
     "lat": "22.3455", "long": "114.1927"},
] + [{"stop": sid, "name_en": en, "name_tc": tc, "name_sc": tc, "lat": lat, "long": lon} for sid, en, tc, lat, lon in (
    ("KA", "KWUN TONG (YUE MAN SQUARE) BUS TERMINUS", "觀塘(裕民坊)總站", "22.3120", "114.2250"),
    ("KB", "THE CHARTERHOUSE", "利景酒店", "22.2765", "114.1810"),
    ("KC", "KENNEDY TOWN BUS TERMINUS", "堅尼地城巴士總站", "22.2812", "114.1282"),
    ("KD", "KENNEDY TOWN BUS TERMINUS", "堅尼地城巴士總站", "22.2813", "114.1283"),
    ("KE", "THE CHARTERHOUSE", "利景酒店", "22.2763", "114.1808"),
    ("KF", "KWUN TONG (YUE MAN SQUARE) BUS TERMINUS", "觀塘(裕民坊)總站", "22.3121", "114.2251"))]}
KMB_RS = {"data": [
    {"route": "1A", "bound": b, "service_type": st, "seq": str(i), "stop": s}
    for b, st, stops in (("O", "1", ["S1", "S2", "S3"]), ("I", "1", ["S4", "S5", "S6"]), ("O", "2", ["S1", "S2"]))
    for i, s in enumerate(stops, 1)
] + [{"route": "101", "bound": b, "service_type": "1", "seq": str(i), "stop": s}
     for b, stops in (("O", ["KA", "KB", "KC"]), ("I", ["KD", "KE", "KF"])) for i, s in enumerate(stops, 1)]}

# Citybus. A11 is Citybus-only; 101 is joint with KMB (directions labelled the other way round, stops
# 15-40 m from KMB's); 1A is a different route from KMB 1A and, like the real 47P, has no *_sc names.
CTB_TS = "2026-12-05T05:00:02+08:00"
CTB_ROUTES = [
    {"co": "CTB", "route": "A11", "orig_en": "Central (Exchange Square)", "orig_tc": "中環 (交易廣場)",
     "orig_sc": "中环 (交易广场)", "dest_en": "Airport (Ground Transportation Centre)", "dest_tc": "機場 (地面運輸中心)",
     "dest_sc": "机场 (地面运输中心)", "data_timestamp": CTB_TS},
    {"co": "CTB", "route": "101", "orig_en": "Kennedy Town", "orig_tc": "堅尼地城", "orig_sc": "坚尼地城",
     "dest_en": "Kwun Tong (Yue Man Square)", "dest_tc": "觀塘 (裕民坊)", "dest_sc": "观塘 (裕民坊)",
     "data_timestamp": CTB_TS},
    {"co": "CTB", "route": "1A", "orig_en": "Happy Valley (Upper)", "orig_tc": "跑馬地 (上)",
     "dest_en": "Central (Macao Ferry)", "dest_tc": "中環 (港澳碼頭)", "data_timestamp": CTB_TS},
]
CTB_RS = {"A11|O": ["001001", "001002", "001003"], "A11|I": ["001004", "001005", "001006"],
          "101|O": ["002001", "002002", "002003"], "101|I": ["002004", "002005", "002006"],
          "1A|O": ["003001", "003002"]}
CTB_STOPS = {sid: {"stop": sid, "name_en": en, "name_tc": tc, "name_sc": sc, "lat": lat, "long": lon}
             for sid, en, tc, sc, lat, lon in (
    ("001001", "Central (Exchange Square)", "中環 (交易廣場)", "中环 (交易广场)", "22.2836", "114.1585"),
    ("001002", "Admiralty Station (Harcourt Road)", "金鐘站 (夏慤道)", "金钟站 (夏悫道)", "22.2790", "114.1650"),
    ("001003", "Airport (Ground Transportation Centre)", "機場 (地面運輸中心)", "机场 (地面运输中心)", "22.3150", "113.9360"),
    ("001004", "Airport (Ground Transportation Centre)", "機場 (地面運輸中心)", "机场 (地面运输中心)", "22.3151", "113.9361"),
    ("001005", "Admiralty Station (Queensway)", "金鐘站 (金鐘道)", "金钟站 (金钟道)", "22.2785", "114.1645"),
    ("001006", "Central (Exchange Square)", "中環 (交易廣場)", "中环 (交易广场)", "22.2837", "114.1586"),
    ("002001", "Kennedy Town", "堅尼地城", "坚尼地城", "22.2810", "114.1280"),
    ("002002", "South Pacific Hotel, Morrison Hill Road", "南洋酒店, 摩理臣山道", "南洋酒店, 摩理臣山道", "22.2762", "114.1806"),
    ("002003", "Kwun Tong (Yue Man Square)", "觀塘 (裕民坊)", "观塘 (裕民坊)", "22.3122", "114.2252"),
    ("002004", "Kwun Tong (Yue Man Square)", "觀塘 (裕民坊)", "观塘 (裕民坊)", "22.3119", "114.2249"),
    ("002005", "Morrison Hill Road, Wan Chai", "摩理臣山道, 灣仔", "摩理臣山道, 湾仔", "22.2766", "114.1811"),
    ("002006", "Kennedy Town", "堅尼地城", "坚尼地城", "22.2811", "114.1281"),
    ("003001", "Happy Valley (Upper)", "跑馬地 (上)", "跑马地 (上)", "22.2644", "114.1886"),
    ("003002", "Central (Macao Ferry)", "中環 (港澳碼頭)", "中环 (港澳码头)", "22.2883", "114.1504"))}
MTR_ROUTES_CSV = (
    "﻿ROUTE_ID,ROUTE_NAME_CHI,ROUTE_NAME_ENG,IS_CIRCULAR,LINE_UP,LINE_DOWN,REFERENCE_ID\n"
    "K76,天恆至天水圍站,Tin Heng to Tin Shui Wai Station,0,K76_TSWS,K76_TH,K76\n"
    "K75A,天水圍站至洪水橋 (循環線),Tin Shui Wai Station to Hung Shui Kiu (Circular),1,K75A_CIR,,K75A\n"
)
MTR_STOPS_CSV = (
    "﻿ROUTE_ID,DIRECTION,STATION_SEQNO,STATION_ID,STATION_LATITUDE,STATION_LONGITUDE,"
    "STATION_NAME_CHI,STATION_NAME_ENG,REFERENCE_ID\n"
    "K76,O,1,K76-U010,22.469006,113.999661,天恆,Tin Heng,K76\n"
    "K76,O,2,K76-U020,22.464353,113.997442,天富苑,Tin Fu Court,K76\n"
    "K76,O,3,K76-U030,22.446556,114.003731,天水圍站,Tin Shui Wai Station,K76\n"
    "K76,I,1,K76-D010,22.446556,114.003731,天水圍站,Tin Shui Wai Station,K76\n"
    "K76,I,2,K76-D020,22.464592,113.997250,天恩邨,Tin Yan Estate,K76\n"
    "K76,I,3,K76-D030,22.469006,113.999661,天恆,Tin Heng,K76\n"
    "K75A,O,1,K75A-U010,22.448000,114.004000,天水圍站 (輕鐵天水圍站),Tin Shui Wai Station (LR Tin Shui Wai Stop),K75A\n"
    "K75A,O,2,K75A-U020,22.440000,113.990000,洪水橋,Hung Shui Kiu,K75A\n"
)


# Green minibus (TD bulk XML). NT 11M: route ID 2001 (both directions) plus 2002, a second route ID for
# the same trip (as on the real 39M); KLN 1A shares its number with KMB 1A. Stop 20000001 is the
# HK1980 grid point of the real stop 20021844 (22.336292, 114.165626 in WGS84).
def xml(tag, rows):
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<dataroot generated="2026-12-08T12:37:07">\n%s</dataroot>' % "".join(
        "<%s>%s</%s>\n" % (tag, "".join("<%s>%s</%s>" % (k, v, k) for k, v in r.items()), tag) for r in rows)).encode()


GMB_STOPS = [  # id, en, tc, X, Y
    ("20000001", "Hang Hau Station Public Transport Interchange", "坑口站公共運輸交匯處", 835110, 821914),
    ("20000002", "Clear Water Bay Road, near  Tai Po Tsai", "清水灣道大埔仔", 835600, 822100),
    ("20000003", "HKUST (North)", "科大(北)", 836000, 822300),
    ("20000004", "Shui Pin Tsuen", "水邊村", 835800, 822200),
    ("20000005", "Lok Fu Minibus Terminus", "樂富小巴總站", 836500, 821000),
    ("20000006", "Wang Tau Hom Estate", "橫頭磡邨", 836700, 820800)]
GMB_RSTOPS = {"2001|1": ["20000001", "20000002", "20000003"], "2001|2": ["20000003", "20000004", "20000001"],
              "2002|1": ["20000001", "20000002", "20000003"], "3001|1": ["20000005", "20000006"]}
GMB_XML = {
    "ROUTE": xml("ROUTE", [
        dict(ROUTE_ID=rid, COMPANY_CODE="GMB", DISTRICT=dist, ROUTE_NAMEC=code, ROUTE_NAMES=code, ROUTE_NAMEE=code,
             LOC_START_NAMEC=s[1], LOC_START_NAMES=s[1], LOC_START_NAMEE=s[0] + " ",
             LOC_END_NAMEC=e[1], LOC_END_NAMES=e[1], LOC_END_NAMEE=e[0])
        for rid, dist, code, s, e in (
            ("2001", "NT", "11M", ("Hang Hau Station", "坑口站"), ("HKUST (North)", "科大(北)")),
            ("2002", "NT", "11M", ("Hang Hau Station", "坑口站"), ("HKUST (North)", "科大(北)")),
            ("3001", "KLN", "1A", ("Lok Fu", "樂富"), ("Wang Tau Hom", "橫頭磡")))]),
    "RSTOP": xml("RSTOP", [
        dict(ROUTE_ID=key.split("|")[0], ROUTE_SEQ=key.split("|")[1], STOP_SEQ=i, STOP_ID=sid,
             STOP_PICK_DROP=2 if i == 1 else 1 if i == len(ids) else 3,
             STOP_NAMEC=n[2], STOP_NAMES=n[2], STOP_NAMEE=n[1])
        for key, ids in GMB_RSTOPS.items() for i, sid in enumerate(ids, 1)
        for n in [next(x for x in GMB_STOPS if x[0] == sid)]]),
    "STOP": xml("STOP", [dict(STOP_ID=sid, STOP_TYPE=2, X=x, Y=y) for sid, _, _, x, y in GMB_STOPS]),
}


def gmb(minutes, sched=False):
    t = (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000+08:00")
    rem = ("Scheduled", "未開出", "未开出") if sched else ("", "", "")
    return {"eta_seq": 1, "diff": minutes, "timestamp": t, "remarks_en": rem[0], "remarks_tc": rem[1],
            "remarks_sc": rem[2]}


GMB_ETA = {
    "20000001": [{"route_id": 2001, "route_seq": 1, "stop_seq": 1, "enabled": True, "eta": [gmb(3, True), gmb(8, True)]},
                 {"route_id": 2002, "route_seq": 1, "stop_seq": 1, "enabled": True, "eta": [gmb(3, True)]},
                 {"route_id": 2001, "route_seq": 2, "stop_seq": 3, "enabled": True, "eta": []}],
    "20000005": [{"route_id": 3001, "route_seq": 1, "stop_seq": 1, "enabled": True, "eta": [gmb(4)]}],
}

# NLB: each routeId is one direction of a route number.
NLB_ROUTES = [{"routeId": 6, "routeNo": "3M", "routeName_e": "Tung Chung Station > Mui Wo Ferry Pier",
               "routeName_c": "東涌站 > 梅窩碼頭", "routeName_s": "东涌站 > 梅窝码头", "overnightRoute": 0, "specialRoute": 0},
              {"routeId": 7, "routeNo": "3M", "routeName_e": "Mui Wo Ferry Pier > Tung Chung Station",
               "routeName_c": "梅窩碼頭 > 東涌站", "routeName_s": "梅窝码头 > 东涌站", "overnightRoute": 0, "specialRoute": 0}]
NLB_STOP_NAMES = {278: ("Tung Chung Station Bus Terminus", "東涌站巴士總站", "22.289862", "113.939616"),
                  279: ("Tung Chung Station Bus Terminus", "東涌站巴士總站", "22.289900", "113.939700"),
                  23: ("Pui O", "貝澳", "22.240000", "113.980000"), 24: ("Pui O", "貝澳", "22.240100", "113.980100"),
                  1: ("Mui Wo Ferry Pier", "梅窩碼頭", "22.264600", "114.000000")}
NLB_STOPS = {"6": [278, 23, 1], "7": [1, 24, 279]}


def nlb_stop(sid):
    en, tc, lat, lon = NLB_STOP_NAMES[sid]
    return {"stopId": sid, "stopName_e": en, "stopName_c": tc, "stopName_s": tc, "latitude": lat, "longitude": lon,
            "fare": "12.5"}


def nlb(minutes, gps=True, variant=""):
    t = (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    return {"estimatedArrivalTime": t, "routeVariantName": variant, "departed": 0, "noGPS": 0 if gps else 1}


NLB_ETA = {("6", "278"): [nlb(5), nlb(25, gps=False, variant="Via: North Lantau Hospital")]}

# Light Rail: 505 Sam Shing <-> Siu Hong, 610 Tuen Mun Ferry Pier <-> Yuen Long, both through Siu Hong.
LRT_CSV = "\ufeff" + "\n".join(
    ["Line Code,Direction,Stop Code,Stop ID,Chinese Name,English Name,Sequence"] +
    ["%s,%s,%s,%s,%s,%s,%d.00" % (route, d, code, sid, tc, en, i)
     for route, d, ids in (("505", "1", ["920", "265", "100"]), ("505", "2", ["100", "265", "920"]),
                           ("610", "1", ["1", "100", "600"]), ("610", "2", ["600", "100", "1"]))
     for i, sid in enumerate(ids, 1)
     for code, tc, en in [{"920": ("SAS", "三聖", "Sam Shing"), "265": ("SIL", "兆麟", "Siu Lun"),
                           "100": ("SIH", "兆康", "Siu Hong"), "1": ("TMF", "屯門碼頭", "Tuen Mun Ferry Pier"),
                           "600": ("YUL", "元朗", "Yuen Long")}[sid]]]) + "\n"


def lrt(route, dest_en, dest_ch, time_en, ad="A", **extra):
    return dict({"train_length": 2, "arrival_departure": ad, "dest_en": dest_en, "dest_ch": dest_ch,
                 "additionalInfo1": "", "routeRemarkEng2": "", "routeRemarkChi2": "", "time_en": time_en,
                 "time_ch": time_en, "special": 0, "route_no": route, "stop": 0}, **extra)


LRT_SCHEDULE = {"100": {"status": 1, "system_time": NOW.strftime("%Y-%m-%d %H:%M:%S"), "platform_list": [
    {"platform_id": 1, "route_list": [lrt("610", "Yuen Long", "元朗", "3 mins"), lrt("610", "Yuen Long", "元朗", "11 mins")]},
    {"platform_id": 2, "route_list": [lrt("610", "Tuen Mun Ferry Pier", "屯門碼頭", "-")]},
    {"platform_id": 5, "route_list": [lrt("505", "Sam Shing", "三聖", "10 mins", "D"),
                                      lrt("", "Sam Shing", "三聖", "25 mins", "D", special=1, additionalInfo1="505*")]}]},
    "265": {"status": 0, "system_time": NOW.strftime("%Y-%m-%d %H:%M:%S"), "platform_list": []}}


def kmb_eta(route, d, st, seq, minutes, rmk="", dest="STAR FERRY"):
    return {"co": "KMB", "route": route, "dir": d, "service_type": st, "seq": seq, "dest_en": dest,
            "dest_tc": "尖沙咀碼頭", "dest_sc": "尖沙咀码头", "eta_seq": 1,
            "eta": iso(minutes) if minutes is not None else None,
            "rmk_en": rmk, "rmk_tc": "原定班次" if rmk == "Scheduled Bus" else rmk, "rmk_sc": rmk,
            "data_timestamp": NOW.isoformat()}


def ctb_eta(route, d, seq, stop, minutes, dest_en="Kwun Tong (Yue Man Square)", dest_tc="觀塘(裕民坊)", rmk=""):
    return {"co": "CTB", "route": route, "dir": d, "seq": seq, "stop": stop, "dest_en": dest_en,
            "dest_tc": dest_tc, "dest_sc": "[%s]" % dest_tc, "eta_seq": 1,
            "eta": iso(minutes) if minutes is not None else "", "rmk_en": rmk, "rmk_tc": rmk, "rmk_sc": rmk,
            "data_timestamp": NOW.isoformat()}


def mtr_bus(line, arr, dep, sched="1", arr_txt="x"):
    return {"arrivalTimeInSecond": str(arr), "arrivalTimeText": arr_txt, "busId": "1",
            "busLocation": {"latitude": 0, "longitude": 0}, "departureTimeInSecond": str(dep),
            "departureTimeText": "x", "isScheduled": sched, "lineRef": line}


MTR_K76 = {"routeName": "K76", "status": "0", "busStop": [
    {"busStopId": "K76-U010", "isSuspended": "0", "bus": [mtr_bus("K76_TSWS", 108000, 300, arr_txt="")]},
    {"busStopId": "K76-U020", "isSuspended": "0", "bus": [mtr_bus("K76_TSWS", 125, 150, sched="0")]},
    {"busStopId": "K76-U030", "isSuspended": "0", "bus": [mtr_bus("K76_TSWS", 400, 0)]},  # terminates
    {"busStopId": "K76-D010", "isSuspended": "0", "bus": [mtr_bus("K76_TH", 108000, 61, arr_txt="")]},
    {"busStopId": "K76-D020", "isSuspended": "0", "bus": [mtr_bus("K76_TH", -200, -250), mtr_bus("K76_TH", 900, 930)]},
    {"busStopId": "K76-D030", "isSuspended": "0", "bus": [mtr_bus("K76_TH", 1200, 0)]},  # terminates
]}


# MTR trains. TKL has a LOHAS Park branch (TKS-*); the real CSV ends with blank rows.
TRAIN_CSV = "\ufeff" + "\n".join(
    ['"Line Code","Direction","Station Code","Station ID","Chinese Name","English Name","Sequence"'] +
    ['"%s","%s","%s","%d","%s","%s",%d.00' % (line, d, code, i, tc, en, seq)
     for i, (line, d, seqs) in enumerate([
         ("TKL", "DT", ["POA", "TKO", "TIK", "YAT", "NOP"]), ("TKL", "UT", ["NOP", "YAT", "TIK", "TKO", "POA"]),
         ("TKL", "TKS-DT", ["LHP", "TKO", "TIK"]), ("TKL", "TKS-UT", ["TIK", "TKO", "LHP"]),
         ("TWL", "DT", ["TSW", "MOK", "CEN"]), ("TWL", "UT", ["CEN", "MOK", "TSW"]),
         ("EAL", "DT", ["LOW", "SHT", "MKK", "ADM"]), ("EAL", "UT", ["ADM", "MKK", "SHT", "LOW"])])
     for seq, code in enumerate(seqs, 1)
     for tc, en in [{
         "POA": ("寶琳", "Po Lam"), "TKO": ("將軍澳", "Tseung Kwan O"), "TIK": ("調景嶺", "Tiu Keng Leng"),
         "YAT": ("油塘", "Yau Tong"), "NOP": ("北角", "North Point"), "LHP": ("康城", "LOHAS Park"),
         "TSW": ("荃灣", "Tsuen Wan"), "MOK": ("旺角", "Mong Kok"), "CEN": ("中環", "Central"),
         "LOW": ("羅湖", "Lo Wu"), "SHT": ("沙田", "Sha Tin"), "MKK": ("旺角東", "Mong Kok East"),
         "ADM": ("金鐘", "Admiralty")}[code]]]) + "\n,,,,,,\n,,,,,,\n"


def train(dest, minutes, plat="1", **extra):
    t = (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")
    return dict({"seq": "1", "dest": dest, "plat": plat, "time": t, "ttnt": str(minutes), "valid": "Y",
                 "source": "-"}, **extra)


def train_resp(line, sta, up=(), down=(), **extra):
    block = {"curr_time": NOW.strftime("%Y-%m-%d %H:%M:%S"), "sys_time": NOW.strftime("%Y-%m-%d %H:%M:%S")}
    if up or down:
        block.update(UP=list(up), DOWN=list(down))
    return dict({"status": 1, "message": "successful", "isdelay": "N", "data": {"%s-%s" % (line, sta): block}},
                **extra)


TRAINS = {
    "TWL-MOK": train_resp("TWL", "MOK", up=[train("TSW", 2), train("TSW", 5)], down=[train("CEN", 3, "2")]),
    "TKL-TKO": train_resp("TKL", "TKO", up=[train("POA", 2), train("LHP", 4)],
                          down=[train("NOP", 3, "2"), train("TIK", 5, "2")]),
    "EAL-LOW": train_resp("EAL", "LOW", down=[train("ADM", 1, timeType="D"), train("ADM", 6, route="RAC")]),
    "EAL-MKK": train_resp("EAL", "MKK", up=[train("LOW", 2, "1"), train("LOW", 4, "2")]),
    "EAL-SHT": {"status": 0, "message": "Special train service arrangements are now in place on this line.",
                "url": "https://www.mtr.com.hk/alert/alert_title_wap.html"},
    "EAL-ADM": train_resp("EAL", "ADM"),  # "data absence": block without UP/DOWN
}


class FakeHTTP:
    """Routes URLs to canned responses and records every call."""

    def __init__(self, eta=None, stop_eta=None, route_eta=None, mtr=None, trains=None, ctb=None,
                 ctb_routes=None, ctb_rs=None, ctb_down=False, gmb=None, nlb=None, lrt=None):
        self.eta, self.stop_eta, self.route_eta, self.mtr = eta or {}, stop_eta or {}, route_eta or {}, mtr or {}
        self.trains = TRAINS if trains is None else trains
        self.ctb = ctb or {}  # "stop/route" -> ETA items
        self.ctb_routes = CTB_ROUTES if ctb_routes is None else ctb_routes
        self.ctb_rs = CTB_RS if ctb_rs is None else ctb_rs
        self.ctb_down = ctb_down  # simulate the CloudFront rate-limit block (HTTP 403)
        self.gmb = GMB_ETA if gmb is None else gmb
        self.nlb = NLB_ETA if nlb is None else nlb
        self.lrt = LRT_SCHEDULE if lrt is None else lrt
        self.etags = {}  # file -> ETag the fake server reports; a matching If-None-Match gets a 304
        self.calls = []

    def static(self, url, etag=None, timeout=30):
        """Stands in for http_static (the TD minibus XML files)."""
        self.calls.append((url, etag))
        f = url.rsplit("/", 1)[1].split("_")[0]
        tag = self.etags.get(f, '"%s-1"' % f)
        if etag == tag:
            return None, tag
        return GMB_XML[f], tag

    def __call__(self, url, body=None, **kw):
        self.calls.append((url, body))
        if "/citybus/" in url:
            return self.citybus(url.split("/citybus/", 1)[1])
        if "/nlb/" in url:
            q = dict(kv.split("=") for kv in url.split("?", 1)[1].split("&"))
            if url.split("/nlb/", 1)[1].startswith("route.php"):
                return json.dumps({"routes": NLB_ROUTES}).encode()
            if q["action"] == "list":
                return json.dumps({"stops": [nlb_stop(x) for x in NLB_STOPS.get(q["routeId"], [])]}).encode()
            items = self.nlb.get((q["routeId"], q["stopId"]), [])
            return json.dumps({"estimatedArrivals": items, "message": "" if items else "no departure"}).encode()
        if "data.etagmb.gov.hk/eta/stop/" in url:
            return json.dumps({"type": "ETA-Stop", "data": self.gmb.get(url.rsplit("/", 1)[1], [])}).encode()
        if "/lrt/getSchedule" in url:
            sid = url.split("station_id=", 1)[1].split("&")[0]
            return json.dumps(self.lrt.get(sid, {"status": 0, "platform_list": []})).encode()
        if "light_rail" in url:
            return LRT_CSV.encode("utf-8")
        if body is not None:
            return json.dumps(self.mtr.get(body["routeName"], {"busStop": []})).encode()
        if "getSchedule.php" in url:
            q = dict(kv.split("=") for kv in url.split("?", 1)[1].split("&"))
            key = "%s-%s" % (q["line"], q["sta"])
            return json.dumps(self.trains.get(key, {"status": 0, "message": "The contents are empty!"})).encode()
        if url.endswith(".csv"):
            if "lines_and_stations" in url:
                return TRAIN_CSV.encode("utf-8")
            return (MTR_ROUTES_CSV if "routes" in url else MTR_STOPS_CSV).encode("utf-8")
        path = url.split("/kmb/", 1)[1]
        static = {"route/": KMB_ROUTES, "stop/": KMB_STOPS, "route-stop/": KMB_RS}
        if path in static:
            return json.dumps(static[path]).encode()
        kind, _, rest = path.partition("/")
        if kind == "route-eta" and rest not in self.route_eta:  # the union of the per-stop fixtures
            data = [it for key, items in sorted(self.eta.items()) if key.split("/", 1)[1] == rest for it in items]
            return json.dumps({"type": kind, "data": data}).encode()
        table = {"eta": self.eta, "stop-eta": self.stop_eta, "route-eta": self.route_eta}[kind]
        return json.dumps({"type": kind, "data": table.get(rest, [])}).encode()

    def citybus(self, path):
        parts = path.split("/")
        if self.ctb_down and parts[0] != "route":
            raise RuntimeError("rt.data.gov.hk/v2/transport/citybus/%s -> HTTP 403" % path)
        if parts[0] == "route":
            data = self.ctb_routes
        elif parts[0] == "route-stop":
            ids = self.ctb_rs.get("%s|%s" % (parts[2], "O" if parts[3] == "outbound" else "I"), [])
            data = [{"co": "CTB", "route": parts[2], "dir": parts[3][0].upper(), "seq": i, "stop": s}
                    for i, s in enumerate(ids, 1)]
        elif parts[0] == "stop":
            data = CTB_STOPS.get(parts[1], {})
        else:  # eta/CTB/stop/route
            data = self.ctb.get("%s/%s" % (parts[2], parts[3]), [])
        return json.dumps({"type": parts[0], "data": data}).encode()

    def count(self, part):
        return sum(1 for u, _ in self.calls if part in u)


def build_fixture_index(fake=None, prev=None):
    fake = fake or FakeHTTP()
    with mock.patch.object(hk, "http", fake), mock.patch.object(hk, "http_static", fake.static), \
            mock.patch.dict(hk.MIN_COUNTS, {k: 1 for k in hk.MIN_COUNTS}):
        d = hk.build_index(prev)
    return d


def run(argv, fake, idx):
    """Run a command against the fixture index; returns (exit code, stdout)."""
    out = io.StringIO()
    with mock.patch.object(hk, "http", fake), mock.patch.object(hk, "now_hkt", lambda: NOW), \
            mock.patch.object(hk, "load_index", lambda allow_refresh=True: idx), \
            mock.patch.object(hk, "pool", lambda host: mock.Mock()), \
            contextlib.redirect_stdout(out):
        code = hk.main(argv)
    return code, out.getvalue()


class TestMatching(unittest.TestCase):
    def test_english_partial_and_abbreviations(self):
        names = ("CHUK YUEN ESTATE BUS TERMINUS", "竹園邨總站", "竹园邨总站")
        self.assertEqual(hk.score("chuk yuen estate bus terminus", names), 100)
        self.assertEqual(hk.score("Chuk Yuen", names), 85)
        self.assertEqual(hk.score("chuk yuen est", names), 85)       # est -> estate
        self.assertEqual(hk.score("yuen terminus", names), 70)       # all words, any order
        self.assertEqual(hk.score("chukyuen", names), 55)             # squashed romanisation
        self.assertEqual(hk.score("lok fu", names), 0)

    def test_acronym_when_nothing_else_matches(self):
        items = [("a", ("Hong Kong University of Science and Technology (North Station)", "", "")),
                 ("b", ("Tsim Sha Tsui Ferry Pier", "", "")), ("c", ("HKUST (SOUTH) BUS TERMINUS", "", ""))]
        self.assertEqual(hk.rank("hkust", items), [(85, "c")])            # a real match wins outright
        self.assertEqual(hk.rank("hkust", items[:2]), [(60, "a")])        # else initials, skipping "of"/"and"
        self.assertEqual(hk.rank("tst", items[:2] + [("d", ("PITT STREET", "", ""))]),
                         [(60, "b"), (55, "d")])                          # above a loose substring hit
        self.assertEqual(hk.rank("xyz", items), [])

    def test_chinese_traditional_simplified_and_variants(self):
        names = ("CHUK YUEN ESTATE BUS TERMINUS", "竹園邨總站", "竹园邨总站")
        self.assertEqual(hk.score("竹園邨總站", names), 100)
        self.assertEqual(hk.score("竹園", names), 85)
        self.assertEqual(hk.score("竹園村", names), 85)               # 村 / 邨 treated alike
        self.assertEqual(hk.score("竹园", names), 85)                 # simplified
        self.assertEqual(hk.score("總站", names), 70)

    def test_staleness_boundary(self):
        built = "2026-12-11T04:00:00+08:00"
        self.assertFalse(hk.is_stale(built, datetime(2026, 12, 11, 5, 0, tzinfo=hk.HKT)))
        self.assertTrue(hk.is_stale(built, datetime(2026, 12, 11, 5, 16, tzinfo=hk.HKT)))
        built = "2026-12-11T06:00:00+08:00"
        self.assertFalse(hk.is_stale(built, datetime(2026, 12, 12, 5, 0, tzinfo=hk.HKT)))
        self.assertTrue(hk.is_stale(built, datetime(2026, 12, 12, 5, 30, tzinfo=hk.HKT)))
        self.assertTrue(hk.is_stale("garbage"))


def reference_score(q, names):
    """The original one-shot scorer: the per-query matcher must agree with it everywhere."""
    if not q:
        return 0
    if hk.CJK.search(q):
        qn, best = hk.norm_zh(q), 0
        for n in names[1:3]:
            nn = hk.norm_zh(n)
            if not nn:
                continue
            if nn == qn:
                return 100
            if nn.startswith(qn):
                best = max(best, 85)
            elif qn in nn:
                best = max(best, 70)
        return best
    qn, nn = hk.norm_en(q), hk.norm_en(names[0])
    if not qn or not nn:
        return 0
    if nn == qn:
        return 100
    if nn.startswith(qn + " "):
        return 85
    if all(any(t.startswith(x) for t in nn.split()) for x in qn.split()):
        return 70
    return 55 if qn.replace(" ", "") in nn.replace(" ", "") else 0


class TestMatcherEquivalence(unittest.TestCase):
    def test_matches_reference_on_bundled_names(self):
        d = hk.read_index(hk.BUNDLED_INDEX)
        names = [tuple(v[:3]) for v in d["kmb"]["stops"].values()] + [tuple(v[:3]) for v in d["ctb"]["stops"].values()]
        queries = ["mong kok", "chuk yuen", "stn", "Tsim Sha Tsui", "kok mong", "mongkok", "rd", "", "!!",
                   "旺角", "竹園村", "金鐘", "中環(港澳碼頭)", "尖沙咀站", "o", "admiralty stn", "St. Paul's"]
        for q in queries:
            m = hk.matcher(q)
            bad = [n for n in names if m(n) != reference_score(q, n)]
            self.assertEqual(bad[:3], [], q)


class FakeResp:
    def __init__(self, body, status=200, headers=None, will_close=False):
        self.body, self.status, self.headers, self.will_close = body, status, headers or {}, will_close

    def read(self):
        return self.body

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


class FakeConn:
    """Stands in for http.client.HTTPSConnection inside hk.Pool."""

    def __init__(self, n, fail_first=False, delay=0, silent=False):
        self.n, self.fail, self.delay, self.silent, self.paths = n, fail_first, delay, silent, []
        self.sock = mock.Mock()

    def request(self, method, path, body=None, headers=None):
        if self.silent:
            import socket
            raise socket.timeout("timed out")
        if self.fail:
            self.fail = False
            raise ConnectionResetError("reset by peer")
        self.paths.append(path)

    def getresponse(self):
        import time
        time.sleep(self.delay)
        return FakeResp(b"conn%d" % self.n)

    def close(self):
        self.sock = None


class TestPool(unittest.TestCase):
    def pool(self, conns, dial_delay=0.0):
        import time
        made = []

        def connect(p):
            time.sleep(dial_delay)
            c = conns[len(made)] if len(made) < len(conns) else FakeConn(len(made))
            made.append(c)
            return c
        patcher = mock.patch.object(hk.Pool, "connect", connect)
        patcher.start()
        self.addCleanup(patcher.stop)
        return hk.Pool("api.example"), made

    def test_keep_alive_reuses_one_connection(self):
        p, made = self.pool([FakeConn(0)])
        for path in ("/a", "/b", "/c"):
            self.assertEqual(p.request("GET", path, None, {}, 2)[2], b"conn0")
        self.assertEqual((len(made), made[0].paths), (1, ["/a", "/b", "/c"]))

    def test_request_waits_for_the_prewarmed_dial(self):
        p, made = self.pool([FakeConn(0)], dial_delay=0.1)
        p.warm(1)
        self.assertEqual(p.request("GET", "/a", None, {}, 2)[2], b"conn0")
        self.assertEqual(len(made), 1)  # no second dial while the warm one was on its way

    def test_parallel_requests_dial_at_most_one_each(self):
        p, made = self.pool([FakeConn(i, delay=0.05) for i in range(8)], dial_delay=0.02)
        out = hk.pmap(lambda i: p.request("GET", "/%d" % i, None, {}, 2)[2], range(8), workers=8)
        self.assertTrue(all(isinstance(x, bytes) for x in out), out)
        self.assertLessEqual(len(made), 8)
        self.assertEqual(sorted(x for c in made for x in c.paths), sorted("/%d" % i for i in range(8)))

    def test_dial_failure_is_reported(self):
        def boom(p):
            raise OSError("nodename nor servname provided")
        with mock.patch.object(hk.Pool, "connect", boom):
            with self.assertRaises(ConnectionError) as cm:
                hk.Pool("api.example").request("GET", "/", None, {}, 1)
        self.assertIn("nodename", str(cm.exception))

    def test_stale_idle_connection_retried_at_once(self):
        p, made = self.pool([FakeConn(0, fail_first=True), FakeConn(1)])
        p.warm(1)
        while not p.idle:
            pass
        p.idle[0].idle_since -= 5  # idle long enough that the server may have closed it
        self.assertEqual(p.request("GET", "/a", None, {}, 2)[2], b"conn1")
        self.assertEqual(len(made), 2)

    def test_silent_kept_connection_clears_the_idle_ones(self):
        p, made = self.pool([FakeConn(0, silent=True), FakeConn(1, silent=True)])
        p.warm(2)
        while len(p.idle) < 2:
            pass
        for c in p.idle:
            c.idle_since -= 5          # kept across calls, e.g. by the warm server; then the network changed
        import socket
        with self.assertRaises(socket.timeout):
            p.request("GET", "/a", None, {}, 2)
        self.assertEqual(p.idle, [])   # the caller's retry dials afresh instead of trying the other one

    def test_proxy_from_environment(self):
        env = {"https_proxy": "http://u%40x:p%3Aw@proxy.local:3128", "no_proxy": "internal.example"}
        with mock.patch.dict(os.environ, env, clear=True):
            host, port, headers = hk.https_proxy("rt.data.gov.hk")
            self.assertEqual((host, port), ("proxy.local", 3128))
            import base64
            self.assertEqual(base64.b64decode(headers["Proxy-Authorization"].split()[1]), b"u@x:p:w")
            self.assertIsNone(hk.https_proxy("internal.example"))
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": "socks5://proxy.local:1080"}, clear=True):
            self.assertIs(hk.https_proxy("rt.data.gov.hk"), False)  # left to urllib
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(hk.https_proxy("rt.data.gov.hk"))


class TestRtCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.path = os.path.join(self.tmp, "rt.marshal")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("HK_ETA_NO_CACHE", None)

    def test_ttl_follows_cache_headers(self):
        import time
        c = hk.RtCache(self.path)
        c.items = {}
        c.put("a", b"A", {"Cache-Control": "max-age=45", "Age": "40"}.get)    # 5 s left
        c.put("b", b"B", {"Cache-Control": "max-age=45", "Age": "44"}.get)    # 1 s left: not worth it
        c.put("c", b"C", {}.get)                                              # no max-age: never cached
        c.put("d", b"D", {"Cache-Control": "max-age=300;"}.get)               # capped
        self.assertEqual(sorted(c.new), ["a", "d"])
        self.assertLessEqual(c.new["d"][0], time.time() + hk.RT_CACHE_MAX_S + 0.1)
        c.flush()
        c2 = hk.RtCache(self.path)
        self.assertEqual((c2.get("a"), c2.get("b"), c2.get("d")), (b"A", None, b"D"))

    def test_http_serves_repeats_from_cache(self):
        calls = []

        def fetch(url, data, headers, timeout):
            calls.append(url)
            return 200, {"Cache-Control": "max-age=45"}.get, b'{"data": []}'
        with mock.patch.object(hk, "fetch", fetch), mock.patch.object(hk, "rt_cache", hk.RtCache(self.path)):
            for _ in range(3):
                self.assertEqual(hk.http("https://api.example/eta/1", cache=True), b'{"data": []}')
            hk.http("https://api.example/eta/1")  # uncached call: always fetched
            self.assertEqual(len(calls), 2)
            os.environ["HK_ETA_NO_CACHE"] = "1"
            hk.http("https://api.example/eta/1", cache=True)
            self.assertEqual(len(calls), 3)


class TestSnapshot(unittest.TestCase):
    def test_second_load_comes_from_snapshot(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        src = os.path.join(tmp, "index.json.gz")
        hk.write_index(build_fixture_index(), src)
        with mock.patch.object(hk, "CACHE_INDEX", src), mock.patch.object(hk, "CACHE_DIR", tmp), \
                mock.patch.object(hk, "SNAPSHOT", os.path.join(tmp, "index.snapshot")):
            first = hk.load_index(allow_refresh=False)
            self.assertIsNotNone(first.snapshot_due)
            hk.write_snapshot(first)
            hk._EN.clear()
            second = hk.load_index(allow_refresh=False)
            self.assertIsNone(second.snapshot_due)
            self.assertEqual(second.kstops, first.kstops)
            self.assertIn("NELSON STREET MONG KOK", hk._EN)  # names come back normalized
            self.assertIn("1A", second.minis("GMB"))         # known without the minibus data...
            self.assertIsNone(second._vops)
            self.assertNotIn("Lok Fu Minibus Terminus", hk._EN)
            self.assertEqual(second.vops["GMB"].vars, first.vops["GMB"].vars)   # ...which loads on use
            self.assertIn("Lok Fu Minibus Terminus", hk._EN)
            os.remove(os.path.join(tmp, "index.snapshot.x"))  # second file lost: read the index instead
            third = hk.load_index(allow_refresh=False)
            self.assertEqual(third.vops["NLB"].vars, first.vops["NLB"].vars)
            os.utime(src, ns=(1, 1))  # the index changed: the snapshot no longer matches
            self.assertIsNotNone(hk.load_index(allow_refresh=False).snapshot_due)


class TestEtaParsing(unittest.TestCase):
    def test_kmb_item(self):
        e = hk.kmb_eta_item(kmb_eta("1A", "O", 1, 1, 5, "Scheduled Bus"), NOW, "en")
        self.assertEqual((e["min"], e["time"], e["sched"], e["note"]), (5, "11:05", True, ""))
        e = hk.kmb_eta_item(kmb_eta("1A", "O", 1, 1, None), NOW, "en")
        self.assertIsNone(e["min"])
        self.assertIn("not running", e["note"])
        e = hk.kmb_eta_item(kmb_eta("1A", "O", 1, 1, None, "The final bus has departed"), NOW, "en")
        self.assertEqual(e["note"], "The final bus has departed")
        self.assertIsNone(hk.kmb_eta_item(kmb_eta("1A", "O", 1, 1, -3), NOW, "en"))  # long gone
        self.assertEqual(hk.kmb_eta_item(kmb_eta("1A", "O", 1, 1, 0), NOW, "en")["min"], 0)

    def test_mtr_item(self):
        e = hk.mtr_eta_item(mtr_bus("L", 108000, 300, arr_txt=""), NOW)   # origin: use departure
        self.assertEqual((e["min"], e["dep"], e["time"]), (5, True, "11:05"))
        e = hk.mtr_eta_item(mtr_bus("L", 125, 150, sched="0"), NOW)
        self.assertEqual((e["min"], e["dep"], e["sched"]), (2, False, False))
        self.assertIsNone(hk.mtr_eta_item(mtr_bus("L", -200, -250), NOW))
        self.assertEqual(hk.mtr_eta_item(mtr_bus("L", 0, -103), NOW)["min"], 0)


class TestIndex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = build_fixture_index()
        cls.idx = hk.Index(cls.d, "fixture")

    def test_build(self):
        self.assertEqual(self.d["kmb"]["rs"]["1A|O|1"], ["S1", "S2", "S3"])
        self.assertTrue(all(r[0] and r[2] for r in self.d["train"]["stations"]))   # blank CSV rows dropped
        self.assertEqual(self.idx.tseq[("TKL", "TKS-UT")], ["TIK", "TKO", "LHP"])
        self.assertEqual(self.idx.tstations["MOK"]["lines"], {"TWL"})
        self.assertEqual(self.d["kmb"]["stops"]["S1"][3:], [22.3454, 114.1926])
        self.assertEqual(self.d["mtr"]["routes"][0][:2], ["K76", "K76"])   # BOM stripped

    def test_mtr_line_destinations(self):
        self.assertEqual(self.idx.mlines["K76_TSWS"]["dest"][0], "Tin Shui Wai Station")
        self.assertEqual(self.idx.mlines["K76_TH"]["dest"][1], "天恆")
        self.assertEqual(self.idx.mlines["K75A_CIR"]["dest"][0], "Hung Shui Kiu (Circular)")
        self.assertIn(("K76_TSWS", "K76-U030"), self.idx.mlast)
        self.assertNotIn(("K75A_CIR", "K75A-U020"), self.idx.mlast)          # circular: no terminus
        self.assertEqual(self.idx.mterminal_only(), {"K76-U030", "K76-D030"})  # arrival-only termini
        self.assertEqual(self.idx.kterminal_only(), {"S3", "S6", "KC", "KF"})

    def test_roundtrip_gzip(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "i.json.gz")
            hk.write_index(self.d, path)
            with gzip.open(path, "rt", encoding="utf-8") as f:
                self.assertEqual(json.load(f), json.loads(json.dumps(self.d)))
        finally:
            shutil.rmtree(tmp)


class TestCommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idx = hk.Index(build_fixture_index(), "fixture")

    def test_kmb_eta_at_named_stop_merges_service_types(self):
        fake = FakeHTTP(eta={
            "S2/1A/1": [kmb_eta("1A", "O", 1, 2, 4), kmb_eta("1A", "O", 1, 2, 12, "Scheduled Bus")],
            "S2/1A/2": [kmb_eta("1A", "O", 2, 2, 8, dest="MONG KOK")],
            "S5/1A/1": [kmb_eta("1A", "I", 1, 2, 6, dest="CHUK YUEN")],
        })
        code, out = run(["eta", "1a", "--stop", "nelson st"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("KMB 1A -> STAR FERRY", out)
        self.assertIn("#2 NELSON STREET MONG KOK: 4 min (11:04), 12 min (11:12)*", out)
        self.assertIn("KMB 1A -> MONG KOK", out)
        self.assertIn("KMB 1A -> CHUK YUEN", out)
        self.assertIn("* = timetable estimate", out)
        self.assertEqual(sorted(u.split("/kmb/")[1] for u, _ in fake.calls),
                         ["route-eta/1A/1", "route-eta/1A/2"])  # one call per service type, not per stop

    def test_kmb_to_filter_and_terminus_excluded(self):
        fake = FakeHTTP(eta={"S4/1A/1": [kmb_eta("1A", "I", 1, 1, 3, dest="CHUK YUEN")]})
        code, out = run(["eta", "1A", "--stop", "star ferry", "--to", "chuk yuen"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("#1 STAR FERRY:", out)    # boarding side only (S3 is where 1A terminates)
        self.assertNotIn("#3 STAR FERRY", out)

    def test_chinese_query_gives_chinese_output(self):
        fake = FakeHTTP(eta={"S1/1A/1": [kmb_eta("1A", "O", 1, 1, 7)], "S1/1A/2": []})
        code, out = run(["eta", "1A", "--stop", "竹園"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("竹園邨總站", out)
        self.assertIn("7 分鐘", out)

    def test_unknown_stop_lists_route_stops(self):
        code, out = run(["eta", "1A", "--stop", "tai po"], FakeHTTP(), self.idx)
        self.assertEqual(code, 1)
        self.assertIn("no stop matching 'tai po'", out)
        self.assertIn("CHUK YUEN ESTATE BUS TERMINUS > NELSON STREET MONG KOK > STAR FERRY", out)

    def test_unknown_route_suggests(self):
        code, out = run(["eta", "1B"], FakeHTTP(), self.idx)
        self.assertEqual(code, 1)
        self.assertIn("unknown route '1B'; similar: 1A", out)

    def test_kmb_route_overview(self):
        fake = FakeHTTP(route_eta={"1A/1": [kmb_eta("1A", "O", 1, 1, 2), kmb_eta("1A", "O", 1, 2, 9),
                                            kmb_eta("1A", "I", 1, 1, 5, dest="CHUK YUEN")]})
        code, out = run(["eta", "1A", "--to", "star"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("#1 CHUK YUEN ESTATE BUS TERMINUS: 2 min", out)
        self.assertIn("#2 NELSON STREET MONG KOK: 9 min", out)
        self.assertNotIn("#3 STAR FERRY", out)        # terminus not listed
        self.assertNotIn("-> CHUK YUEN", out)         # --to dropped the other direction
        code, out = run(["eta", "1A"], fake, self.idx)
        self.assertIn("special services 2 exist", out)
        self.assertIn("KMB 1A -> CHUK YUEN", out)

    def test_kmb_near(self):
        fake = FakeHTTP(eta={"S2/1A/1": [kmb_eta("1A", "O", 1, 2, 3)], "S2/1A/2": [],
                             "S5/1A/1": [kmb_eta("1A", "I", 1, 2, 5, dest="CHUK YUEN")]})
        code, out = run(["eta", "1A", "--near", "22.3190,114.1690", "--json"], fake, self.idx)
        self.assertEqual(code, 0, out)
        res = json.loads(out)["results"]
        self.assertEqual({r["stop_id"] for r in res}, {"S2", "S5"})
        self.assertTrue(all(r["dist_m"] < 30 for r in res))

    def test_mtr_eta_origin_and_terminus(self):
        fake = FakeHTTP(mtr={"K76": MTR_K76})
        code, out = run(["eta", "K76", "--stop", "tin heng"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("MTR Bus K76 -> Tin Shui Wai Station", out)
        self.assertIn("#1 Tin Heng: 5 min (departs 11:05)*", out)
        self.assertNotIn("#3 Tin Heng", out)         # K76_TH terminates at Tin Heng
        self.assertEqual(fake.calls[0][1], {"language": "en", "routeName": "K76"})

    def test_mtr_overview_and_departed_bus_dropped(self):
        code, out = run(["eta", "K76", "--to", "tin heng"], FakeHTTP(mtr={"K76": MTR_K76}), self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("#1 Tin Shui Wai Station: 1 min (departs 11:01)*", out)
        self.assertIn("#2 Tin Yan Estate: 15 min (11:15)*", out)   # -200 s bus dropped
        self.assertNotIn("#3 Tin Shui Wai Station", out)

    def test_mtr_no_service(self):
        fake = FakeHTTP(mtr={"K76": {"busStop": [], "routeStatusRemarkTitle": "Arrival time temporarily not available"}})
        code, out = run(["eta", "K76", "--stop", "tin heng"], fake, self.idx)
        self.assertEqual(code, 1)
        self.assertIn("temporarily not available", out)

    def test_stop_searches_both_operators_and_collapses_idle_routes(self):
        fake = FakeHTTP(
            stop_eta={"S3": [kmb_eta("1A", "O", 1, 3, 2)],                       # terminating: dropped
                      "S4": [kmb_eta("1A", "I", 1, 1, 6, dest="CHUK YUEN"),
                             kmb_eta("2", "I", 1, 1, None, dest="SO UK")]},
            mtr={"K76": MTR_K76})
        code, out = run(["stop", "star ferry"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("KMB stop STAR FERRY", out)
        self.assertIn("1A -> CHUK YUEN: 6 min (11:06)", out)
        self.assertIn("no ETA now: 2", out)
        self.assertIn("no departures reported now", out)   # S3 only has terminating buses
        code, out = run(["stop", "Tin Shui Wai Station", "--op", "mtr"], FakeHTTP(mtr={"K76": MTR_K76}), self.idx)
        self.assertIn("MTR Bus stop Tin Shui Wai Station\n", out)
        self.assertIn("K76 -> Tin Heng: 1 min (departs 11:01)*", out)

    def test_nearby_sorted_by_distance(self):
        fake = FakeHTTP(stop_eta={"S2": [kmb_eta("1A", "O", 1, 2, 4)], "S5": [kmb_eta("1A", "I", 1, 2, 9, dest="CHUK YUEN")]})
        code, out = run(["nearby", "22.3190", "114.1690", "--json"], fake, self.idx)
        self.assertEqual(code, 0, out)
        res = json.loads(out)["results"]
        self.assertEqual([r["stop_id"] for r in res], ["S2", "S5"])
        self.assertLessEqual(res[0]["dist_m"], res[1]["dist_m"])

    def test_upstream_failure_is_reported_not_crashing(self):
        def boom(url, body=None, **kw):
            raise RuntimeError("data.etabus.gov.hk -> HTTP 503")
        code, out = run(["stop", "S2"], boom, self.idx)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 503", out)

    def test_offline_commands_make_no_requests(self):
        fake = FakeHTTP()
        self.assertEqual(run(["route", "K76"], fake, self.idx)[0], 0)
        code, out = run(["find", "竹園"], fake, self.idx)
        self.assertIn("[S1] routes: 1A", out)
        self.assertEqual(fake.calls, [])


class TestCitybus(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = build_fixture_index()
        cls.idx = hk.Index(cls.d, "fixture")

    # ---- static data
    def test_index_and_joint_route_detection(self):
        self.assertEqual(self.d["ctb"]["rs"]["A11|O"], ["001001", "001002", "001003"])
        self.assertEqual(self.d["ctb"]["source_ts"], CTB_TS)
        self.assertEqual(self.idx.croutes["1A"]["O"], ("Central (Macao Ferry)", "中環 (港澳碼頭)", "中環 (港澳碼頭)"))
        self.assertEqual(self.idx.joint("101"), {"KMB": {"O": "I", "I": "O"}, "CTB": {"I": "O", "O": "I"}})
        self.assertIsNone(self.idx.joint("1A"))      # same number, different routes
        self.assertIsNone(self.idx.joint("A11"))     # Citybus only
        self.assertEqual(self.idx.partner("101", "CTB", "O", "002002"), ("I", "KE"))
        self.assertEqual(self.idx.partner("101", "KMB", "O", "KB"), ("I", "002005"))

    def test_refresh_is_incremental(self):
        prev = self.d["ctb"]
        fake = FakeHTTP()
        with mock.patch.object(hk, "http", fake):
            same = hk.build_ctb(prev)
        self.assertEqual(len(fake.calls), 1)          # unchanged data_timestamp: route list only
        self.assertEqual(same["rs"], prev["rs"])
        new_routes = CTB_ROUTES + [dict(CTB_ROUTES[0], route="A12")]
        new_rs = dict(CTB_RS, **{"A12|O": ["001001", "009999"]})
        fake = FakeHTTP(ctb_routes=new_routes, ctb_rs=new_rs)
        with mock.patch.object(hk, "http", fake):
            quick = hk.build_ctb(prev, quick=True)  # sync catch-up for a route the index lacks
        self.assertEqual(fake.count("/route-stop/"), 2)                  # A12 out/in only
        self.assertEqual([u for u, _ in fake.calls if "/stop/" in u and "route-stop" not in u],
                         [hk.CTB_BASE + "/stop/009999"])                    # only the unseen stop
        self.assertEqual(quick["rs"]["A12|O"], ["001001", "009999"])
        self.assertEqual(quick["built"], prev["built"])   # a full sync is still due
        changed = [dict(r, data_timestamp="2026-12-12T05:00:02+08:00") for r in CTB_ROUTES]
        fake = FakeHTTP(ctb_routes=changed)
        with mock.patch.object(hk, "http", fake):
            full = hk.build_ctb(prev)
        self.assertEqual(fake.count("/route-stop/"), 6)                  # republished: every list again
        self.assertEqual(fake.count("/stop/"), 0)                         # but no known stop again
        self.assertEqual(full["source_ts"], "2026-12-12T05:00:02+08:00")

    def test_crawl_stops_when_rate_limited(self):
        many = [dict(CTB_ROUTES[0], route="R%d" % i) for i in range(200)]
        fake = FakeHTTP(ctb_routes=many, ctb_down=True)
        with mock.patch.object(hk, "http", fake), self.assertRaises(RuntimeError) as cm:
            hk.build_ctb({}, force=True)
        self.assertIn("HTTP 403", str(cm.exception))
        self.assertLessEqual(fake.count("/route-stop/"), 48)            # gave up after one batch, not 400

    # ---- real-time
    def test_citybus_route_at_stop(self):
        fake = FakeHTTP(ctb={
            "001002/A11": [ctb_eta("A11", "O", 2, "001002", 4, "Airport (Ground Transportation Centre)", "機場(地面運輸中心)"),
                           ctb_eta("A11", "O", 2, "001002", 19, "Airport (Ground Transportation Centre)", "機場(地面運輸中心)")],
            "001005/A11": [ctb_eta("A11", "I", 2, "001005", 7, "Central (Exchange Square)", "中環(交易廣場)")]})
        code, out = run(["eta", "a11", "--stop", "admiralty"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Citybus A11 -> Airport (Ground Transportation Centre)", out)
        self.assertIn("#2 Admiralty Station (Harcourt Road): 4 min (11:04), 19 min (11:19)", out)
        self.assertIn("#2 Admiralty Station (Queensway): 7 min (11:07)", out)
        self.assertEqual(fake.count("/eta/CTB/"), 2)

    def test_citybus_origin_departs_and_simplified_destination(self):
        fake = FakeHTTP(ctb={"001001/A11": [
            ctb_eta("A11", "O", 1, "001001", 10, "Airport (Ground Transportation Centre)", "機場(地面運輸中心)"),
            ctb_eta("A11", "I", 3, "001001", 2, "Central (Exchange Square)", "中環(交易廣場)")]})  # terminates
        code, out = run(["eta", "A11", "--stop", "001001", "--lang", "sc"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Citybus A11 -> 机场 (地面运输中心)", out)   # not the feed's "[機場(地面運輸中心)]"
        self.assertIn("10 分钟 (开出 11:10)", out)
        self.assertNotIn("中环", out.split("\n", 1)[1].replace("中环 (交易广场)", ""))

    def test_joint_route_merges_both_operators_at_one_kerb(self):
        fake = FakeHTTP(
            eta={"KE/101/1": [kmb_eta("101", "I", 1, 2, 3, dest="KWUN TONG (YUE MAN SQUARE)"),
                              kmb_eta("101", "I", 1, 2, 12, "Scheduled Bus", dest="KWUN TONG (YUE MAN SQUARE)")]},
            ctb={"002002/101": [ctb_eta("101", "O", 2, "002002", 6),
                                ctb_eta("101", "O", 2, "002002", None, rmk="KMB Cycle")]})
        code, out = run(["eta", "101", "--stop", "morrison hill", "--to", "kwun tong"], fake, self.idx)
        self.assertEqual(code, 0, out)
        # Citybus names match the query better, so its kerb anchors; KMB's stop 30 m away is paired with it
        self.assertIn("KMB/Citybus 101 -> Kwun Tong (Yue Man Square)", out)
        self.assertIn("#2 South Pacific Hotel, Morrison Hill Road: 3 min (11:03), 6 min (11:06), "
                      "12 min (11:12)*", out)
        self.assertNotIn("KMB Cycle", out)
        self.assertEqual((fake.count("/eta/CTB/"), fake.count("/kmb/route-eta/")), (1, 1))
        code, out = run(["eta", "101", "--stop", "charterhouse", "--to", "kwun tong", "--json"], fake, self.idx)
        res = json.loads(out)["results"]
        self.assertEqual(len(res), 1)
        self.assertEqual((res[0]["op"], res[0]["stop_id"], res[0]["also_stop_id"]), ("KMB+CTB", "KE", "002002"))
        self.assertEqual([e["co"] for e in res[0]["etas"]], ["KMB", "CTB", "KMB"])

    def test_joint_route_to_filter_matching_one_operators_wording(self):
        fake = FakeHTTP(eta={"KE/101/1": [kmb_eta("101", "I", 1, 2, 3, dest="KWUN TONG (YUE MAN SQUARE)")]},
                        ctb={"002002/101": [ctb_eta("101", "O", 2, "002002", 6)]})
        for to in ("kwun tong", "yue man square"):   # Citybus's wording only / both
            code, out = run(["eta", "101", "--stop", "morrison hill", "--to", to], fake, self.idx)
            self.assertEqual(code, 0, out)
            self.assertIn("Morrison Hill Road: 3 min (11:03), 6 min (11:06)", out)
            self.assertNotIn("Kennedy", out)
        _, out = run(["eta", "101", "--stop", "morrison hill", "--ids"], fake, self.idx)
        self.assertIn("#2 South Pacific Hotel, Morrison Hill Road [002002/KE]: 3 min", out)   # both companies' IDs

    def test_place_name_fallback_per_direction(self):
        fake = FakeHTTP(ctb={"001002/A11": [ctb_eta("A11", "O", 2, "001002", 4, "Airport", "機場")],
                             "001005/A11": [ctb_eta("A11", "I", 2, "001005", 9, "Central (Exchange Square)", "中環")]})
        code, out = run(["eta", "A11", "--stop", "harcourt"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("#2 Admiralty Station (Harcourt Road): 4 min", out)   # named
        self.assertIn("#2 Admiralty Station (Queensway): 9 min", out)       # nearest, other direction
        self.assertIn("in one direction no stop named 'harcourt'; showing the stop nearest that place", out)
        fake = FakeHTTP(ctb={"001001/A11": [ctb_eta("A11", "O", 1, "001001", 3, "Airport", "機場")]})
        code, out = run(["eta", "A11", "--stop", "exchange square"], fake, self.idx)
        self.assertNotIn("nearest", out)              # the inbound A11 ends at Exchange Square: not offered
        self.assertEqual(fake.count("/eta/CTB/"), 1)

    def test_idle_special_service_hidden_next_to_running_main_service(self):
        fake = FakeHTTP(eta={"S2/1A/1": [kmb_eta("1A", "O", 1, 2, 4)],
                             "S2/1A/2": [kmb_eta("1A", "O", 2, 2, None, dest="MONG KOK")],
                             "S5/1A/1": [kmb_eta("1A", "I", 1, 2, 6, dest="CHUK YUEN")]})
        code, out = run(["eta", "1A", "--stop", "nelson st"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertNotIn("MONG KOK", out.replace("NELSON STREET MONG KOK", ""))
        # joint route: KMB's main service has no bus of its own, Citybus's buses make the stop busy
        fake = FakeHTTP(eta={"KE/101/1": [kmb_eta("101", "I", 1, 2, None, dest="YUE MAN SQUARE")]},
                        ctb={"002002/101": [ctb_eta("101", "O", 2, "002002", 6)]})
        code, out = run(["eta", "101", "--stop", "charterhouse", "--to", "kwun tong"], fake, self.idx)
        self.assertIn("THE CHARTERHOUSE: 6 min (11:06)", out)
        self.assertNotIn("not running", out)

    def test_joint_route_when_one_operator_has_nothing(self):
        fake = FakeHTTP(ctb={"002002/101": [ctb_eta("101", "O", 2, "002002", 5)]})  # no KMB bus due
        code, out = run(["eta", "101", "--stop", "charterhouse", "--to", "kwun tong"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("THE CHARTERHOUSE: 5 min (11:05)", out)

    def test_same_number_different_routes(self):
        fake = FakeHTTP(ctb={"003001/1A": [ctb_eta("1A", "O", 1, "003001", 8, "Central (Macao Ferry)", "中環(港澳碼頭)")]},
                        eta={"S2/1A/1": [kmb_eta("1A", "O", 1, 2, 4)]})
        code, out = run(["eta", "1A", "--stop", "happy valley"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Citybus 1A -> Central (Macao Ferry)", out)
        self.assertNotIn("KMB", out)                 # KMB 1A's "no stop matching" note is dropped
        code, out = run(["eta", "1A", "--stop", "nelson st"], fake, self.idx)
        self.assertIn("KMB 1A -> STAR FERRY", out)
        self.assertNotIn("Citybus", out)

    def test_stop_view_merges_joint_routes_and_skips_duplicate_kerbs(self):
        fake = FakeHTTP(stop_eta={"KE": [kmb_eta("101", "I", 1, 2, 3, dest="KWUN TONG (YUE MAN SQUARE)")],
                                  "KB": [kmb_eta("101", "O", 1, 2, 5, dest="KENNEDY TOWN")]},
                        ctb={"002002/101": [ctb_eta("101", "O", 2, "002002", 6)],
                             "002005/101": [ctb_eta("101", "I", 2, "002005", 9, "Kennedy Town", "堅尼地城")]})
        code, out = run(["stop", "morrison hill"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Citybus stop South Pacific Hotel, Morrison Hill Road", out)
        self.assertIn("101 (KMB+Citybus) -> Kwun Tong (Yue Man Square): 3 min (11:03), 6 min (11:06)", out)
        self.assertIn("101 (KMB+Citybus) -> Kennedy Town: 5 min (11:05), 9 min (11:09)", out)
        self.assertNotIn("KMB stop", out)            # KMB kerbs were fetched only to merge
        code, out = run(["nearby", "22.2763", "114.1808", "--radius", "100"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("KMB stop THE CHARTERHOUSE (0m away)", out)
        self.assertNotIn("Citybus stop South Pacific", out)   # same kerb as KE on its only route
        self.assertIn("101 (KMB+Citybus) -> KWUN TONG (YUE MAN SQUARE): 3 min (11:03), 6 min (11:06)", out)

    def test_citybus_down_is_a_note(self):
        fake = FakeHTTP(ctb_down=True)
        code, out = run(["eta", "A11", "--stop", "admiralty"], fake, self.idx)
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", out)

    def test_find_and_route_offline(self):
        fake = FakeHTTP()
        _, out = run(["find", "admiralty", "--op", "ctb"], fake, self.idx)
        self.assertIn("Citybus Admiralty Station (Harcourt Road) [001002] routes: A11", out)
        _, out = run(["route", "101"], fake, self.idx)
        self.assertIn("[joint KMB/Citybus route: ETAs include both]", out)
        self.assertNotIn("Citybus 101", out)
        _, out = run(["route", "A11", "--to", "airport"], fake, self.idx)
        self.assertIn("Citybus A11 Central (Exchange Square) -> Airport (Ground Transportation Centre) (dir O, 3 stops)",
                      out)
        self.assertEqual(fake.calls, [])


class TestTrains(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.idx = hk.Index(build_fixture_index(), "fixture")

    def test_exact_station_name_beats_prefix(self):
        self.assertEqual(hk.resolve_stations(self.idx, "mong kok"), ["MOK"])      # not Mong Kok East
        self.assertEqual(hk.resolve_stations(self.idx, "Mong Kok Station"), ["MOK"])
        self.assertEqual(hk.resolve_stations(self.idx, "旺角站"), ["MOK"])
        self.assertEqual(hk.resolve_stations(self.idx, "mkk"), ["MKK"])            # station code
        self.assertEqual(hk.resolve_stations(self.idx, "lohas"), ["LHP"])

    def test_train_at_station(self):
        fake = FakeHTTP()
        code, out = run(["train", "mong kok"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("MTR Tsuen Wan Line @ Mong Kok [MOK]", out)
        self.assertIn("-> Tsuen Wan (plat 1): 2 min (11:02), 5 min (11:05)", out)
        self.assertIn("-> Central (plat 2): 3 min (11:03)", out)
        self.assertEqual([c[0].split("?")[1] for c in fake.calls], ["line=TWL&sta=MOK"])

    def test_to_respects_branches_and_short_workings(self):
        _, out = run(["train", "TKO", "--to", "yau tong"], FakeHTTP(), self.idx)
        self.assertIn("-> North Point", out)
        self.assertNotIn("Tiu Keng Leng (", out)      # TIK short working never reaches Yau Tong
        self.assertNotIn("Po Lam", out)
        _, out = run(["train", "TKO", "--to", "lohas park"], FakeHTTP(), self.idx)
        self.assertIn("-> LOHAS Park (plat 1): 4 min", out)
        self.assertNotIn("Po Lam", out)
        _, out = run(["train", "TKO", "--to", "tiu keng leng"], FakeHTTP(), self.idx)
        self.assertIn("-> North Point", out)
        self.assertIn("-> Tiu Keng Leng", out)

    def test_eal_departure_racecourse_and_mixed_platforms(self):
        _, out = run(["train", "lo wu"], FakeHTTP(), self.idx)
        self.assertIn("-> Admiralty (plat 1): 1 min (departs 11:01), 6 min (11:06) [via Racecourse]", out)
        _, out = run(["train", "mong kok east"], FakeHTTP(), self.idx)
        self.assertIn("-> Lo Wu: 2 min (11:02, plat 1), 4 min (11:04, plat 2)", out)

    def test_special_arrangement_and_data_absence_are_notes(self):
        code, out = run(["train", "sha tin"], FakeHTTP(), self.idx)
        self.assertEqual(code, 1)
        self.assertIn("Special train service arrangements", out)
        self.assertIn("mtr.com.hk/alert", out)
        code, out = run(["train", "admiralty"], FakeHTTP(), self.idx)
        self.assertEqual(code, 1)
        self.assertIn("not publishing train times", out)

    def test_eta_accepts_line_code_and_chinese(self):
        code, out = run(["eta", "TWL", "--stop", "旺角", "--to", "中環"], FakeHTTP(), self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("MTR 荃灣綫 -> 中環", out)
        self.assertIn("旺角 月台 2 [MOK]: 3 分鐘 (11:03)", out)

    def test_errors(self):
        code, out = run(["train", "mong kok", "--line", "TKL"], FakeHTTP(), self.idx)
        self.assertIn("Mong Kok is not on the Tseung Kwan O Line", out)
        fake = FakeHTTP()
        code, out = run(["train", "tsuen wan", "--to", "po lam"], fake, self.idx)
        self.assertEqual(code, 1)
        self.assertIn("no direct train from Tsuen Wan to Po Lam", out)
        self.assertEqual(fake.calls, [])               # decided offline, no request made
        code, out = run(["train", "xyz station"], FakeHTTP(), self.idx)
        self.assertEqual(code, 1)

    def test_find_and_route_offline(self):
        fake = FakeHTTP()
        _, out = run(["find", "tseung kwan o"], fake, self.idx)
        self.assertIn("MTR station Tseung Kwan O [TKO] lines: Tseung Kwan O Line", out)
        _, out = run(["route", "TKL"], fake, self.idx)
        self.assertIn("MTR Tseung Kwan O Line -> LOHAS Park (TKS-UT, 3 stations)", out)
        self.assertEqual(fake.calls, [])


class TestMinibusNlbLightRail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = build_fixture_index()
        cls.idx = hk.Index(cls.d, "fixture")

    # ---- static data
    def test_hk80_grid_to_wgs84(self):
        lat, lon = hk.hk80_to_wgs84(835110, 821914)        # real stop 20021844; the API says 22.336290,114.165636
        self.assertAlmostEqual(lat, 22.336289, places=6)
        self.assertAlmostEqual(lon, 114.165624, places=6)

    def test_index(self):
        g = self.d["gmb"]
        self.assertEqual(g["stops"]["20000001"][:2], ["Hang Hau Station Public Transport Interchange", "坑口站公共運輸交匯處"])
        self.assertEqual(g["stops"]["20000001"][3:], [22.336289, 114.165624])
        self.assertEqual(g["stops"]["20000002"][0], "Clear Water Bay Road, near Tai Po Tsai")   # spaces squeezed
        self.assertEqual(g["rs"]["2001|2"], ["20000003", "20000004", "20000001"])
        v = self.idx.vops["GMB"].vars["2001|2"]
        self.assertEqual((v["route"], v["area"], v["orig"][0], v["dest"][0]), ("11M", "NT", "HKUST (North)", "Hang Hau Station"))
        self.assertEqual(self.idx.vops["GMB"].routes_at("20000003"), ["11M"])   # boards 2001|2 there
        self.assertEqual(self.idx.vops["NLB"].vars["6"]["dest"], ("Mui Wo Ferry Pier", "梅窩碼頭", "梅窝码头"))
        self.assertEqual(self.idx.vops["NLB"].terminal_only(), {"279"})          # "1" is 7's origin
        self.assertEqual(self.idx.lseq[("610", "1")], ["1", "100", "600"])
        self.assertEqual(self.idx.lstops["100"]["routes"], {"505", "610"})

    def test_refresh_reuses_unchanged_files(self):
        fake = FakeHTTP()
        d = build_fixture_index(fake, prev=self.d)
        self.assertEqual(d["gmb"], self.d["gmb"])
        self.assertEqual([e for u, e in fake.calls if u.endswith(".xml")], [self.d["gmb"]["etag"][f]
                                                                            for f in ("ROUTE", "RSTOP", "STOP")])
        self.assertEqual(fake.count("action=list&routeId"), 0)     # NLB route list unchanged: no stop lists
        fake = FakeHTTP()
        fake.etags["RSTOP"] = '"RSTOP-2"'
        d = build_fixture_index(fake, prev=self.d)
        self.assertEqual(d["gmb"]["etag"]["RSTOP"], '"RSTOP-2"')
        self.assertEqual(len([u for u, _ in fake.calls if u.endswith(".xml")]), 5)   # 3 checks + 2 unchanged files

    # ---- minibus
    def test_minibus_at_stop_merges_route_ids(self):
        fake = FakeHTTP()
        code, out = run(["eta", "11M", "--stop", "hang hau"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Minibus 11M (New Territories) -> HKUST (North)", out)
        self.assertIn("#1 Hang Hau Station Public Transport Interchange: 3 min (11:03)*, 8 min (11:08)*", out)
        self.assertEqual(out.count("Hang Hau Station Public"), 1)     # 2002 runs the same trip: one line
        self.assertIn("* = timetable estimate", out)
        self.assertEqual([u for u, _ in fake.calls], [hk.GMB_BASE + "/eta/stop/20000001"])

    def test_bus_number_wins_over_minibus(self):
        fake = FakeHTTP(eta={"S1/1A/1": [kmb_eta("1A", "O", 1, 1, 5)]})
        code, out = run(["eta", "1A", "--stop", "chuk yuen"], fake, self.idx)
        self.assertIn("KMB 1A -> STAR FERRY", out)
        self.assertNotIn("minibus", out)                  # minibus 1A does not stop there: not worth a line
        self.assertEqual(fake.count("etagmb"), 0)
        lat, lon = self.d["gmb"]["stops"]["20000005"][3:]    # at Lok Fu: KMB 1A is 1.4 km away, minibus 1A here
        fake = FakeHTTP(eta={"S2/1A/1": [kmb_eta("1A", "O", 1, 2, 4)]})
        code, out = run(["eta", "1A", "--near", "%s,%s" % (lat, lon)], fake, self.idx)
        self.assertIn("#2 NELSON STREET MONG KOK (1446m away): 4 min", out)
        self.assertIn("note: 1A is also a minibus (Kowloon) route stopping there: add --op gmb for it", out)
        self.assertEqual(fake.count("etagmb"), 0)
        code, out = run(["eta", "1A", "--stop", "lok fu"], FakeHTTP(), self.idx)   # on no bus 1A: the minibus
        self.assertEqual(code, 0, out)
        self.assertIn("Minibus 1A (Kowloon) -> Wang Tau Hom", out)
        self.assertNotIn("KMB 1A: no stop", out)
        code, out = run(["eta", "1A", "--op", "gmb"], FakeHTTP(), self.idx)
        self.assertIn("#1 Lok Fu Minibus Terminus: 4 min (11:04)", out)
        code, out = run(["eta", "1A", "--stop", "nowhere"], FakeHTTP(), self.idx)
        self.assertIn("note: Minibus 1A: no stop matching 'nowhere'\n", out)        # one line next to KMB's list

    def test_minibus_stop_nearby_find_route(self):
        code, out = run(["stop", "坑口站"], FakeHTTP(), self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Minibus stop 坑口站公共運輸交匯處", out)
        self.assertIn("11M -> 科大(北): 3 分鐘 (11:03)*, 8 分鐘 (11:08)*", out)
        code, out = run(["nearby", "22.3363", "114.1656", "--op", "gmb", "--json"], FakeHTTP(), self.idx)
        self.assertEqual(json.loads(out)["results"][0]["stop_id"], "20000001")
        fake = FakeHTTP()
        _, out = run(["find", "hang hau", "--op", "gmb"], fake, self.idx)
        self.assertIn("Minibus stop Hang Hau Station Public Transport Interchange [20000001] routes: 11M", out)
        _, out = run(["route", "11M"], fake, self.idx)
        self.assertIn("Minibus 11M (New Territories) Hang Hau Station -> HKUST (North) (id 2001|1, 3 stops)", out)
        self.assertEqual(fake.calls, [])

    # ---- NLB
    def test_nlb_eta_and_stop(self):
        fake = FakeHTTP()
        code, out = run(["eta", "3M", "--stop", "tung chung"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("NLB 3M -> Mui Wo Ferry Pier", out)
        self.assertIn("#1 Tung Chung Station Bus Terminus: 5 min (11:05), 25 min (11:25)* "
                      "[Via: North Lantau Hospital]", out)
        self.assertEqual([u.split("?")[1] for u, _ in fake.calls],
                         ["action=estimatedArrivals&routeId=6&stopId=278&language=en"])   # 7 ends there
        fake = FakeHTTP()
        code, out = run(["stop", "mui wo"], fake, self.idx)
        self.assertIn("NLB stop Mui Wo Ferry Pier", out)
        self.assertIn("no ETA now: 3M", out)
        self.assertEqual(fake.count("stopId="), 1)                    # route 7 only: 6 terminates there

    # ---- Light Rail
    def test_lrt_station(self):
        fake = FakeHTTP()
        code, out = run(["lrt", "siu hong"], fake, self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Light Rail @ Siu Hong [100]", out)
        self.assertIn("  505 -> Sam Shing (plat 5): 10 min (departs 11:10)", out)
        self.assertIn("  505* -> Sam Shing (plat 5): 25 min (departs 11:25)", out)   # special service
        self.assertIn("  610 -> Yuen Long (plat 1): 3 min (11:03), 11 min (11:11)", out)
        self.assertIn("  610 -> Tuen Mun Ferry Pier (plat 2): arriving (11:00)", out)
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("with_special=1", fake.calls[0][0])
        _, out = run(["lrt", "兆康", "--route", "505"], FakeHTTP(), self.idx)
        self.assertIn("505 -> 三聖 (月台 5): 10 分鐘 (開出 11:10)", out)
        self.assertNotIn("610", out)
        _, out = run(["lrt", "SIH", "--to", "yuen long"], FakeHTTP(), self.idx)    # by stop code
        self.assertIn("610 -> Yuen Long", out)
        self.assertNotIn("Tuen Mun Ferry Pier", out)
        self.assertNotIn("505", out)
        code, out = run(["lrt", "siu lun"], FakeHTTP(), self.idx)
        self.assertEqual(code, 1)
        self.assertIn("Light Rail @ Siu Lun: MTR reports an alert or no data", out)

    def test_lrt_through_eta_route_find(self):
        code, out = run(["eta", "505", "--stop", "siu hong"], FakeHTTP(), self.idx)
        self.assertEqual(code, 0, out)
        self.assertIn("Light Rail 505 -> Sam Shing", out)
        self.assertIn("Siu Hong plat 5 [100]: 10 min (departs 11:10)", out)
        code, out = run(["eta", "505"], FakeHTTP(), self.idx)
        self.assertIn("Light Rail 505: pass --stop <stop> (stops: Sam Shing > Siu Lun > Siu Hong)", out)
        fake = FakeHTTP()
        _, out = run(["find", "siu hong"], fake, self.idx)
        self.assertIn("Light Rail stop Siu Hong [100] routes: 505 610", out)
        _, out = run(["route", "610"], fake, self.idx)
        self.assertIn("Light Rail 610 Tuen Mun Ferry Pier -> Yuen Long (dir 1, 3 stops)", out)
        self.assertEqual(fake.calls, [])


@unittest.skipUnless(os.name == "posix", "the warm server uses a Unix socket")
class TestWarmServer(unittest.TestCase):
    """The launcher, a real server process and offline commands (no network)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("HK_ETA_")}
        self.env.update(HK_ETA_DATA_DIR=self.tmp, HK_ETA_NO_AUTO_REFRESH="1", HK_ETA_SERVER_IDLE="20")
        spec = importlib.util.spec_from_file_location("hk_eta_launcher", SCRIPT)
        self.launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.launcher)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.path = self.launcher.server_path()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.stop_server)   # cleanups run last-in first-out: stop it, then delete the folder

    def cli(self, *args, env=None):
        p = subprocess.run([sys.executable, SCRIPT] + list(args), capture_output=True, text=True,
                           env=dict(self.env, **(env or {})), timeout=30)
        return p.returncode, p.stdout, p.stderr

    def talk(self, req):
        import socket
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(10)
        s.connect(self.path)
        s.sendall(json.dumps(req).encode() + b"\n")
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        s.close()
        return json.loads(data)

    def wait_for(self, cond, what, timeout=10):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return
            time.sleep(0.05)
        self.fail("timed out waiting for " + what)

    def up(self):
        try:
            return "pid" in self.talk({"ping": True})
        except OSError:
            return False

    def stop_server(self):
        run = os.path.dirname(self.path)
        for name in (os.listdir(run) if os.path.isdir(run) else []):
            if name.endswith(".sock"):
                self.path = os.path.join(run, name)
                try:
                    self.talk({"key": None})   # a wrong key makes it exit
                except OSError:
                    pass

    def test_second_call_is_served_and_identical(self):
        code, cold, _ = self.cli("find", "chuk yuen")
        self.assertEqual(code, 0)
        self.wait_for(self.up, "the server to start")
        code, warm, _ = self.cli("find", "chuk yuen")
        self.assertEqual((code, warm), (0, cold))
        code, out, err = self.cli("route", "1A", "--bogus")        # argparse error, through the server
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments: --bogus", err)
        self.assertEqual(self.talk({"ping": True})["served"], 2)
        self.assertEqual(os.stat(self.path).st_mode & 0o077, 0)                    # socket: owner only
        self.assertEqual(os.stat(os.path.dirname(self.path)).st_mode & 0o077, 0)   # run/ is private

    def test_other_settings_get_their_own_server_and_off_switch(self):
        self.cli("find", "chuk yuen")
        self.wait_for(self.up, "the server to start")
        code, out, _ = self.cli("find", "chuk yuen", env={"HK_ETA_NO_SERVER": "1"})
        self.assertEqual(code, 0)
        self.assertEqual(self.talk({"ping": True})["served"], 0)   # ran in-process
        with mock.patch.dict(os.environ, dict(self.env, HK_ETA_NO_CACHE="1"), clear=True):
            self.assertNotEqual(self.launcher.server_path(), self.path)

    def test_changed_script_makes_it_exit(self):
        self.cli("route", "K76")
        self.wait_for(self.up, "the server to start")
        self.assertEqual(self.talk({"argv": ["route", "K76"], "key": [1, 2]}), {"restart": True})
        self.wait_for(lambda: not os.path.exists(self.path), "the server to exit")
        self.assertFalse(os.path.exists(self.path + ".started"))   # a normal exit, not a crash

    def test_updated_skill_replaces_the_server_without_back_off(self):
        skill = os.path.join(self.tmp, "skill")
        shutil.copytree(os.path.dirname(os.path.dirname(SCRIPT)), skill,
                        ignore=shutil.ignore_patterns("__pycache__"))
        script = os.path.join(skill, "scripts", "hk_eta.py")
        run = lambda: subprocess.run([sys.executable, script, "route", "K76"], capture_output=True,
                                     text=True, env=self.env, timeout=30)
        run()
        self.wait_for(self.up, "the server to start")
        old = self.talk({"ping": True})["pid"]
        core = os.path.join(skill, "scripts", "hk_eta_core.py")
        with open(core, "a") as f:
            f.write("\n# updated\n")                  # a new version of the skill
        self.assertEqual(run().returncode, 0)        # answered in-process
        self.wait_for(lambda: self.up() and self.talk({"ping": True})["pid"] != old, "the new server")
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.path), "failed")))

    def test_idle_exit_and_back_off_after_early_death(self):
        self.env["HK_ETA_SERVER_IDLE"] = "1"
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.path = self.launcher.server_path()
        self.cli("route", "K76")
        self.wait_for(lambda: os.path.exists(self.path), "the server to start")
        self.wait_for(lambda: not os.path.exists(self.path), "the idle exit", timeout=15)
        run = os.path.dirname(self.path)
        open(self.path + ".started", "w").close()          # as if a server had started and been killed
        os.utime(self.path + ".started", (time.time() - 60, time.time() - 60))
        self.env["HK_ETA_SERVER_IDLE"] = "600"
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.path = self.launcher.server_path()
        open(self.path + ".started", "w").close()
        os.utime(self.path + ".started", (time.time() - 60, time.time() - 60))
        self.cli("route", "K76")
        self.assertTrue(os.path.exists(os.path.join(run, "failed")))   # died young: stop starting servers
        time.sleep(0.5)
        self.assertFalse(os.path.exists(self.path))


@unittest.skipUnless(os.environ.get("HK_ETA_LIVE"), "set HK_ETA_LIVE=1 to hit the real APIs")
class TestLive(unittest.TestCase):
    def cli(self, *args):
        env = dict(os.environ, HK_ETA_NO_AUTO_REFRESH="1", HK_ETA_NO_SERVER="1")
        p = subprocess.run([sys.executable, SCRIPT] + list(args), capture_output=True, text=True, env=env, timeout=30)
        return p.returncode, p.stdout + p.stderr

    def test_kmb(self):
        code, out = self.cli("eta", "1", "--stop", "chuk yuen")
        self.assertNotEqual(code, 2, out)
        self.assertIn("KMB 1 ->", out)

    def test_mtr(self):
        code, out = self.cli("eta", "K76", "--to", "tin shui wai")
        self.assertNotEqual(code, 2, out)

    def test_stop(self):
        code, out = self.cli("stop", "Tin Shui Wai Station")
        self.assertNotEqual(code, 2, out)

    def test_citybus_and_joint(self):
        code, out = self.cli("eta", "A11", "--stop", "north point")
        self.assertNotEqual(code, 2, out)
        self.assertIn("Citybus A11", out)
        code, out = self.cli("eta", "101", "--stop", "morrison hill")
        self.assertNotEqual(code, 2, out)
        self.assertNotIn("HTTP", out)

    def test_train(self):
        code, out = self.cli("train", "admiralty")
        self.assertNotEqual(code, 2, out)
        self.assertIn("MTR ", out)

    def test_minibus_nlb_light_rail(self):
        code, out = self.cli("eta", "11M", "--stop", "hang hau")
        self.assertNotEqual(code, 2, out)
        self.assertIn("Minibus 11M", out)
        code, out = self.cli("eta", "3M", "--op", "nlb", "--stop", "tung chung")
        self.assertNotEqual(code, 2, out)
        self.assertIn("NLB 3M", out)
        code, out = self.cli("lrt", "siu hong")
        self.assertNotEqual(code, 2, out)
        self.assertIn("Light Rail @ Siu Hong", out)


if __name__ == "__main__":
    unittest.main()
