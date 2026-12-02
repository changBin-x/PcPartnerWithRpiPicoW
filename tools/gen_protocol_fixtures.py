"""生成 UDP 指标报文的协议一致性测试数据集。

固件里的 `metrics_parser.c` 是 C 实现，PC 端的 `pc_metrics/protocol.py`
是 Python 实现；两者必须对「哪些报文合法」达成完全一致的判断，否则现场
会出现收不到数据却查不出原因的故障。本脚本用 **真实的 Python 编码器**
造出合法报文，再手写一批应当被拒绝的报文，输出成 C 头文件供
`test_protocol_conformance.c` 逐条断言。

用法：

    python3 tools/gen_protocol_fixtures.py

输出：pico_freertos_firmware/tests/generated/udp_packets_data.h
"""

import json
import pathlib
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from pc_metrics.protocol import (  # noqa: E402
    MAX_PACKET_BYTES,
    PACKET_VERSION,
    encode_packet,
)

OUTPUT = (
    REPO_ROOT
    / "pico_freertos_firmware"
    / "tests"
    / "generated"
    / "udp_packets_data.h"
)

# 与 metrics_parser.h 的 MetricsParseResult 枚举顺序严格一致。
PARSE_OK = 0
PARSE_INVALID_JSON = 1
PARSE_MISSING_FIELD = 2
PARSE_INVALID_VERSION = 3
PARSE_INVALID_VALUE = 4
PARSE_STALE_SEQ = 5

# 与 udp_control.h 的 UdpControlType 枚举顺序严格一致。
CTL_NONE = 0
CTL_THEME = 1
CTL_WX = 2
CTL_PROBE = 3

LABELS = {"cpu_label": "CPU", "gpu_label": "GPU", "ram_label": "16G"}

HEADER = """\
/* 本文件由 tools/gen_protocol_fixtures.py 生成，请勿手工编辑。
 * 合法报文来自 PC 端真实的 pc_metrics.protocol.encode_packet，
 * 非法报文为手写样本；两侧判断必须完全一致。 */
#ifndef PICO_FREERTOS_FIRMWARE_TESTS_GENERATED_UDP_PACKETS_DATA_H_
#define PICO_FREERTOS_FIRMWARE_TESTS_GENERATED_UDP_PACKETS_DATA_H_

typedef struct {
  const char* name;   /* 用例名称。 */
  int expected;       /* 期望的 MetricsParseResult 取值。 */
  const char* packet; /* 报文字节内容（不含结尾 NUL）。 */
  unsigned int length;
} UdpPacketCase;

static const UdpPacketCase kUdpPacketCases[] = {
"""

FOOTER = """\
};

static const unsigned int kUdpPacketCaseCount =
    sizeof(kUdpPacketCases) / sizeof(kUdpPacketCases[0]);
"""

CTL_HEADER = """\

typedef struct {
  const char* name;   /* 用例名称。 */
  int expected_ok;    /* 期望 udp_control_parse 返回值（1=成功，0=拒绝）。 */
  int expected_type;  /* 期望 UdpControlType（0=None,1=Theme,2=Wx,3=Probe）。 */
  const char* packet; /* 报文字节内容（不含结尾 NUL）。 */
  unsigned int length;
} UdpCtlCase;

static const UdpCtlCase kUdpCtlCases[] = {
"""

CTL_FOOTER = """\
};

static const unsigned int kUdpCtlCaseCount =
    sizeof(kUdpCtlCases) / sizeof(kUdpCtlCases[0]);
"""

END_GUARD = """\

#endif /* PICO_FREERTOS_FIRMWARE_TESTS_GENERATED_UDP_PACKETS_DATA_H_ */
"""


def c_literal(payload):
    """把字节串转义成 C 字符串字面量（使用定长 3 位八进制避免十六进制贪婪拼接）。"""
    out = []
    for byte in payload:
        char = chr(byte)
        if char == '"':
            out.append('\\"')
        elif char == "\\":
            out.append("\\\\")
        elif 0x20 <= byte < 0x7F:
            out.append(char)
        else:
            out.append(f"\\{byte:03o}")
    return "".join(out)


def _c_name_literal(name):
    """把用例名称转义为安全的 C 字符串字面量（保留可读 UTF-8）。"""
    return (
        name.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _encode(**kwargs):
    """使用默认身份标签编码（可通过关键字参数覆盖）。"""
    fields = dict(LABELS)
    fields.update(kwargs)
    return encode_packet(**fields)


def valid_cases():
    """用真实 Python 编码器构造的合法报文。"""
    return [
        (
            "典型值",
            _encode(
                seq=1, sampled_at=1762400000, cpu=42, gpu=15, ram=61,
                rx=1.5, tx=0.25,
            ),
        ),
        (
            "无独显 gpu 为 null",
            _encode(
                seq=2, sampled_at=1762400001, cpu=7, gpu=None, ram=33,
                rx=0.0, tx=0.0,
            ),
        ),
        (
            "全部取值为零的边界",
            _encode(
                seq=3, sampled_at=1762400002, cpu=0, gpu=0, ram=0,
                rx=0, tx=0,
            ),
        ),
        (
            "百分比上界 100",
            _encode(
                seq=4, sampled_at=1762400003, cpu=100, gpu=100, ram=100,
                rx=999.99, tx=1234.5,
            ),
        ),
        (
            "浮点百分比",
            _encode(
                seq=5, sampled_at=1762400004, cpu=42.5, gpu=0.0, ram=61.25,
                rx=0.001, tx=0.002,
            ),
        ),
        (
            "自定义身份标签",
            _encode(
                seq=6, sampled_at=1762400005, cpu=10, gpu=None, ram=20,
                rx=0, tx=0, cpu_label="Orin NX", gpu_label="Orin nvgpu",
                ram_label="16G",
            ),
        ),
        (
            "显存回退：利用率为 null 且带显存",
            _encode(
                seq=7, sampled_at=1762400006, cpu=18, gpu=None, ram=52,
                rx=0.4, tx=0.1, gpu_mem_used=963, gpu_mem_total=2004,
            ),
        ),
        (
            "旧版 v2 报文（无显存字段）",
            b'{"v":2,"seq":8,"ts":1762400007,"cpu":9,"gpu":null,"ram":44,'
            b'"rx":0,"tx":0,"cpu_label":"CPU","gpu_label":"GPU",'
            b'"ram_label":"16G"}',
        ),
    ]


def _invalid_payload(**overrides):
    """构造基础合法指标载荷并按覆盖项注入非法字段。"""
    payload = {
        "v": PACKET_VERSION,
        "seq": 1,
        "ts": 1762400000,
        "cpu": 1,
        "gpu": 1,
        "ram": 1,
        "rx": 1,
        "tx": 1,
        **LABELS,
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


def invalid_cases():
    """应当被固件解析器拒绝的报文。"""
    return [
        (
            "空报文",
            b"",
            PARSE_INVALID_JSON,
        ),
        (
            "非 JSON 文本",
            b"hello",
            PARSE_INVALID_JSON,
        ),
        (
            "根节点是数组",
            b"[1,2,3]",
            PARSE_INVALID_JSON,
        ),
        (
            "旧版 v1 八字段",
            json.dumps(
                {
                    "v": 1, "seq": 1, "ts": 1762400000,
                    "cpu": 1, "gpu": 1, "ram": 1, "rx": 1, "tx": 1,
                }
            ).encode(),
            PARSE_MISSING_FIELD,
        ),
        (
            "版本号为已废弃的 1",
            _invalid_payload(v=1),
            PARSE_INVALID_VERSION,
        ),
        (
            "版本号不支持",
            _invalid_payload(v=PACKET_VERSION + 1),
            PARSE_INVALID_VERSION,
        ),
        (
            "缺少 ram 字段",
            json.dumps(
                {
                    "v": PACKET_VERSION, "seq": 1, "ts": 1762400000,
                    "cpu": 1, "gpu": 1, "rx": 1, "tx": 1, **LABELS,
                }
            ).encode(),
            PARSE_MISSING_FIELD,
        ),
        (
            "缺少 cpu_label 字段",
            json.dumps(
                {
                    "v": PACKET_VERSION, "seq": 1, "ts": 1762400000,
                    "cpu": 1, "gpu": 1, "ram": 1, "rx": 1, "tx": 1,
                    "gpu_label": "GPU", "ram_label": "16G",
                }
            ).encode(),
            PARSE_MISSING_FIELD,
        ),
        (
            "cpu 超出 100",
            _invalid_payload(cpu=101),
            PARSE_INVALID_VALUE,
        ),
        (
            "cpu 为负数",
            _invalid_payload(cpu=-1),
            PARSE_INVALID_VALUE,
        ),
        (
            "ts 为零",
            _invalid_payload(ts=0),
            PARSE_INVALID_VALUE,
        ),
        (
            "gpu 类型错误",
            _invalid_payload(gpu="abc"),
            PARSE_INVALID_VALUE,
        ),
        (
            "cpu_label 为空",
            _invalid_payload(cpu_label=""),
            PARSE_INVALID_VALUE,
        ),
        (
            "cpu_label 含非 ASCII",
            json.dumps(
                {
                    "v": PACKET_VERSION, "seq": 1, "ts": 1762400000,
                    "cpu": 1, "gpu": 1, "ram": 1, "rx": 1, "tx": 1,
                    "cpu_label": "处理器", "gpu_label": "GPU",
                    "ram_label": "16G",
                },
                ensure_ascii=False,
            ).encode(),
            PARSE_INVALID_VALUE,
        ),
        (
            "尾部有非空白垃圾",
            _encode(
                seq=9, sampled_at=1762400000, cpu=1, gpu=1, ram=1,
                rx=1, tx=1,
            )
            + b"XYZ",
            PARSE_INVALID_JSON,
        ),
        (
            "seq 为负数",
            _invalid_payload(seq=-3),
            PARSE_INVALID_VALUE,
        ),
        (
            "显存只给已用量",
            _invalid_payload(gpu_mem_used=963),
            PARSE_INVALID_VALUE,
        ),
        (
            "显存已用超过总量",
            _invalid_payload(gpu_mem_used=4096, gpu_mem_total=2004),
            PARSE_INVALID_VALUE,
        ),
        (
            "显存总量为零",
            _invalid_payload(gpu_mem_used=0, gpu_mem_total=0),
            PARSE_INVALID_VALUE,
        ),
    ]


def _dump_ctl(obj):
    """将控制或心跳字典序列化为紧凑 UTF-8 JSON 字节串。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def ctl_cases():
    """构造 UDP 控制报文（theme / wx / probe）的跨语言一致性用例。"""
    eight_cjk = "一二三四五六七八"
    nine_cjk = "一二三四五六七八九"
    return [
        (
            "合法 theme 切换",
            1,
            CTL_THEME,
            _dump_ctl({"c": "theme", "id": 0}),
        ),
        (
            "合法 wx 负浮点四舍五入与十六进制相邻文本",
            1,
            CTL_WX,
            _dump_ctl({
                "c": "wx",
                "t": -2.6,
                "wt": "雾A",
                "city": "扬州",
                "ts": 1764000000,
            }),
        ),
        (
            "合法 wx 温度下界 -80",
            1,
            CTL_WX,
            _dump_ctl({
                "c": "wx",
                "t": -80,
                "wt": "冰",
                "city": "漠河",
                "ts": 1,
            }),
        ),
        (
            "合法 wx 温度上界 70",
            1,
            CTL_WX,
            _dump_ctl({
                "c": "wx",
                "t": 70,
                "wt": "酷热",
                "city": "吐鲁番",
                "ts": 4294967295,
            }),
        ),
        (
            "合法 wx 24 字节 UTF-8 边界",
            1,
            CTL_WX,
            _dump_ctl({
                "c": "wx",
                "t": 10,
                "wt": eight_cjk,
                "city": eight_cjk,
                "ts": 1764000000,
            }),
        ),
        (
            "合法 probe 带尾部空白",
            1,
            CTL_PROBE,
            _dump_ctl({"c": "probe"}) + b"\r\n ",
        ),
        (
            "非法 theme 越界 id 9",
            0,
            CTL_NONE,
            _dump_ctl({"c": "theme", "id": 9}),
        ),
        (
            "非法 theme 负数 id -1",
            0,
            CTL_NONE,
            _dump_ctl({"c": "theme", "id": -1}),
        ),
        (
            "非法 theme 浮点 id 1.5",
            0,
            CTL_NONE,
            _dump_ctl({"c": "theme", "id": 1.5}),
        ),
        (
            "非法 theme 布尔 id",
            0,
            CTL_NONE,
            _dump_ctl({"c": "theme", "id": True}),
        ),
        (
            "非法 wx 温度超上界 99",
            0,
            CTL_NONE,
            _dump_ctl({
                "c": "wx",
                "t": 99,
                "wt": "晴",
                "city": "上海",
                "ts": 1764000000,
            }),
        ),
        (
            "非法 wx 温度超下界 -81",
            0,
            CTL_NONE,
            _dump_ctl({
                "c": "wx",
                "t": -81,
                "wt": "冻",
                "city": "漠河",
                "ts": 1764000000,
            }),
        ),
        (
            "非法 wx 超 24 字节 UTF-8",
            0,
            CTL_NONE,
            _dump_ctl({
                "c": "wx",
                "t": 10,
                "wt": nine_cjk,
                "city": "扬州",
                "ts": 1764000000,
            }),
        ),
        (
            "非法 wx 空天气文本",
            0,
            CTL_NONE,
            _dump_ctl({
                "c": "wx",
                "t": 10,
                "wt": "",
                "city": "扬州",
                "ts": 1,
            }),
        ),
        (
            "非法 wx ts 为零",
            0,
            CTL_NONE,
            _dump_ctl({
                "c": "wx",
                "t": 10,
                "wt": "晴",
                "city": "扬州",
                "ts": 0,
            }),
        ),
        (
            "非法 wx 缺少 wt 字段",
            0,
            CTL_NONE,
            _dump_ctl({
                "c": "wx",
                "t": 10,
                "city": "扬州",
                "ts": 1764000000,
            }),
        ),
        (
            "非法 probe 尾部垃圾",
            0,
            CTL_NONE,
            _dump_ctl({"c": "probe"}) + b"TAIL",
        ),
        (
            "非法 probe 内嵌 NUL",
            0,
            CTL_NONE,
            _dump_ctl({"c": "probe"}) + b"\x00",
        ),
        (
            "非法未知命令 unknown",
            0,
            CTL_NONE,
            _dump_ctl({"c": "unknown"}),
        ),
    ]


def hbeat_sample():
    """构造 HBEAT 心跳标准样例 JSON 字节串。"""
    return _dump_ctl(
        {"hb": 1, "th": 0, "fw": "1.5.0", "rssi": -58, "mode": 1}
    )


def main():
    """生成包含指标、控制与心跳一致性夹具的 C 头文件。"""
    cases = []
    for name, payload in valid_cases():
        cases.append((name, PARSE_OK, payload))
    cases.extend(
        (name, expected, payload)
        for name, payload, expected in invalid_cases()
    )

    lines = [HEADER]
    for name, expected, payload in cases:
        if len(payload) > MAX_PACKET_BYTES:
            raise SystemExit(
                f"用例 {name} 超过 {MAX_PACKET_BYTES} 字节上限"
            )
        lines.append(
            f'    {{"{_c_name_literal(name)}", {expected}, '
            f'"{c_literal(payload)}", {len(payload)}}},\n'
        )
    lines.append(FOOTER)

    ctl_items = ctl_cases()
    lines.append(CTL_HEADER)
    for name, expected_ok, expected_type, payload in ctl_items:
        if len(payload) > MAX_PACKET_BYTES:
            raise SystemExit(
                f"CTL 用例 {name} 超过 {MAX_PACKET_BYTES} 字节上限"
            )
        lines.append(
            f'    {{"{_c_name_literal(name)}", {expected_ok}, '
            f'{expected_type}, "{c_literal(payload)}", {len(payload)}}},\n'
        )
    lines.append(CTL_FOOTER)

    hb_payload = hbeat_sample()
    lines.append(
        f'\nstatic const char kHbeatSampleJson[] = '
        f'"{c_literal(hb_payload)}";\n'
    )
    lines.append(END_GUARD)

    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text("".join(lines), encoding="utf-8")
    print(
        f"OK: 已生成 {OUTPUT.relative_to(REPO_ROOT)}"
        f"（metrics {len(cases)} 条 / ctl {len(ctl_items)} 条 / hbeat 1 条）"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
