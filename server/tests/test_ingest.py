"""Sentence parsing, multi-part assembly and field extraction (no database needed).

Run from the server folder:  python -m pytest
"""
from pyais import decode

from app.ingest import Ingestor, haversine_km, parse_sentence, summarise

POS_A = "!AIVDM,1,1,,A,17`B0KhP1j<2d>1UDfH80VHEP000,0*73"
STATIC_1 = "!AIVDM,2,1,0,A,57`B0Kh2;=`1`l77;?@HuHD5ER0EQ18E=<00000t2P<4400005B0C1SCkk`0,0*1E"
STATIC_2 = "!AIVDM,2,2,0,A,PF@00000000,2*42"
POS_B = "!AIVDM,1,1,,B,B7`B0oP0?S0Jt@IBTVPI3wV00000,0*5D"
MOORED = "!AIVDM,1,1,,A,17`B1CEP00<2TqAUEQt>4?vMP000,0*54"
BASE = "!AIVDM,1,1,,A,404pP0AvbvV`0<2VG1UE5l000000,0*44"


def test_parse_accepts_good_and_rejects_bad():
    assert parse_sentence(POS_A)[:5] == (1, 1, "", "A", "17`B0KhP1j<2d>1UDfH80VHEP000")
    assert parse_sentence(POS_A[:-2] + "00") is None            # wrong checksum
    assert parse_sentence("$GPGGA,123519,4807.038,N") is None   # not AIS
    assert parse_sentence("!AIVDO" + POS_A[6:]) is None         # own-ship report
    assert parse_sentence("") is None


def test_parse_strips_tag_block_and_whitespace():
    assert parse_sentence("\\s:bluff,c:1700000000*5A\\" + POS_A + "\r\n")[5] == POS_A


def test_multipart_assembly_per_node():
    ing = Ingestor(hub=None)
    assert ing._assemble(1, STATIC_1) is None
    assert ing._assemble(2, STATIC_2) is None        # second half from another node must not complete it
    key, sentences = ing._assemble(1, STATIC_2)
    assert sentences == [STATIC_1, STATIC_2]
    info = summarise(decode(*[s.encode() for s in sentences]).asdict())
    assert info["static"]["name"] == "FOVEAUX EXPRESS"
    assert info["static"]["callsign"] == "ZMA1234"
    assert info["static"]["destination"] == "HALFMOON BAY"
    assert info["ais_class"] == "A" and "pos" not in info


def test_position_fields():
    a = summarise(decode(POS_A.encode()).asdict())
    assert a["mmsi"] == 512000111 and a["ais_class"] == "A" and a["kind"] == "vessel"
    assert abs(a["pos"][0] + 46.62) < 1e-4 and abs(a["pos"][1] - 168.36) < 1e-4
    assert round(a["sog"], 1) == 11.4 and a["cog"] == 205.0 and a["heading"] == 204

    b = summarise(decode(POS_B.encode()).asdict())
    assert b["ais_class"] == "B" and b["heading"] is None       # 511 = not available

    m = summarise(decode(MOORED.encode()).asdict())
    assert m["cog"] is None and m["nav_status"] == 5            # 360 = not available

    base = summarise(decode(BASE.encode()).asdict())
    assert base["kind"] == "base"


def test_haversine():
    # Bluff to Halfmoon Bay (Stewart Island) is roughly 36 km
    assert 30 < haversine_km(-46.60, 168.34, -46.90, 168.13) < 42
