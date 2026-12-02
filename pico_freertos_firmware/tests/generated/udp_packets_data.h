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
    {"典型值", 0, "{\"v\":3,\"seq\":1,\"ts\":1762400000,\"cpu\":42,\"gpu\":15,\"ram\":61,\"rx\":1.5,\"tx\":0.25,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 172},
    {"无独显 gpu 为 null", 0, "{\"v\":3,\"seq\":2,\"ts\":1762400001,\"cpu\":7,\"gpu\":null,\"ram\":33,\"rx\":0.0,\"tx\":0.0,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 172},
    {"全部取值为零的边界", 0, "{\"v\":3,\"seq\":3,\"ts\":1762400002,\"cpu\":0,\"gpu\":0,\"ram\":0,\"rx\":0,\"tx\":0,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 164},
    {"百分比上界 100", 0, "{\"v\":3,\"seq\":4,\"ts\":1762400003,\"cpu\":100,\"gpu\":100,\"ram\":100,\"rx\":999.99,\"tx\":1234.5,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 180},
    {"浮点百分比", 0, "{\"v\":3,\"seq\":5,\"ts\":1762400004,\"cpu\":42.5,\"gpu\":0.0,\"ram\":61.25,\"rx\":0.001,\"tx\":0.002,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 181},
    {"自定义身份标签", 0, "{\"v\":3,\"seq\":6,\"ts\":1762400005,\"cpu\":10,\"gpu\":null,\"ram\":20,\"rx\":0,\"tx\":0,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"Orin NX\",\"gpu_label\":\"Orin nvgpu\",\"ram_label\":\"16G\"}", 180},
    {"显存回退：利用率为 null 且带显存", 0, "{\"v\":3,\"seq\":7,\"ts\":1762400006,\"cpu\":18,\"gpu\":null,\"ram\":52,\"rx\":0.4,\"tx\":0.1,\"gpu_mem_used\":963,\"gpu_mem_total\":2004,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 172},
    {"旧版 v2 报文（无显存字段）", 0, "{\"v\":2,\"seq\":8,\"ts\":1762400007,\"cpu\":9,\"gpu\":null,\"ram\":44,\"rx\":0,\"tx\":0,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}", 127},
    {"空报文", 1, "", 0},
    {"非 JSON 文本", 1, "hello", 5},
    {"根节点是数组", 1, "[1,2,3]", 7},
    {"旧版 v1 八字段", 2, "{\"v\": 1, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1}", 84},
    {"版本号为已废弃的 1", 3, "{\"v\": 1, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 144},
    {"版本号不支持", 3, "{\"v\": 4, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 144},
    {"缺少 ram 字段", 2, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 134},
    {"缺少 cpu_label 字段", 2, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 124},
    {"cpu 超出 100", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 101, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 146},
    {"cpu 为负数", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": -1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 145},
    {"ts 为零", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 0, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 135},
    {"gpu 类型错误", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": \"abc\", \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 148},
    {"cpu_label 为空", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 141},
    {"cpu_label 含非 ASCII", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"\345\244\204\347\220\206\345\231\250\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 150},
    {"尾部有非空白垃圾", 1, "{\"v\":3,\"seq\":9,\"ts\":1762400000,\"cpu\":1,\"gpu\":1,\"ram\":1,\"rx\":1,\"tx\":1,\"gpu_mem_used\":null,\"gpu_mem_total\":null,\"cpu_label\":\"CPU\",\"gpu_label\":\"GPU\",\"ram_label\":\"16G\"}XYZ", 167},
    {"seq 为负数", 4, "{\"v\": 3, \"seq\": -3, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\"}", 145},
    {"显存只给已用量", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\", \"gpu_mem_used\": 963}", 165},
    {"显存已用超过总量", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\", \"gpu_mem_used\": 4096, \"gpu_mem_total\": 2004}", 189},
    {"显存总量为零", 4, "{\"v\": 3, \"seq\": 1, \"ts\": 1762400000, \"cpu\": 1, \"gpu\": 1, \"ram\": 1, \"rx\": 1, \"tx\": 1, \"cpu_label\": \"CPU\", \"gpu_label\": \"GPU\", \"ram_label\": \"16G\", \"gpu_mem_used\": 0, \"gpu_mem_total\": 0}", 183},
};

static const unsigned int kUdpPacketCaseCount =
    sizeof(kUdpPacketCases) / sizeof(kUdpPacketCases[0]);

typedef struct {
  const char* name;   /* 用例名称。 */
  int expected_ok;    /* 期望 udp_control_parse 返回值（1=成功，0=拒绝）。 */
  int expected_type;  /* 期望 UdpControlType（0=None,1=Theme,2=Wx,3=Probe）。 */
  const char* packet; /* 报文字节内容（不含结尾 NUL）。 */
  unsigned int length;
} UdpCtlCase;

static const UdpCtlCase kUdpCtlCases[] = {
    {"合法 theme 切换", 1, 1, "{\"c\":\"theme\",\"id\":0}", 20},
    {"合法 wx 负浮点四舍五入与十六进制相邻文本", 1, 2, "{\"c\":\"wx\",\"t\":-2.6,\"wt\":\"\351\233\276A\",\"city\":\"\346\211\254\345\267\236\",\"ts\":1764000000}", 63},
    {"合法 wx 温度下界 -80", 1, 2, "{\"c\":\"wx\",\"t\":-80,\"wt\":\"\345\206\260\",\"city\":\"\346\274\240\346\262\263\",\"ts\":1}", 52},
    {"合法 wx 温度上界 70", 1, 2, "{\"c\":\"wx\",\"t\":70,\"wt\":\"\351\205\267\347\203\255\",\"city\":\"\345\220\220\351\262\201\347\225\252\",\"ts\":4294967295}", 66},
    {"合法 wx 24 字节 UTF-8 边界", 1, 2, "{\"c\":\"wx\",\"t\":10,\"wt\":\"\344\270\200\344\272\214\344\270\211\345\233\233\344\272\224\345\205\255\344\270\203\345\205\253\",\"city\":\"\344\270\200\344\272\214\344\270\211\345\233\233\344\272\224\345\205\255\344\270\203\345\205\253\",\"ts\":1764000000}", 99},
    {"合法 probe 带尾部空白", 1, 3, "{\"c\":\"probe\"}\015\012 ", 16},
    {"非法 theme 越界 id 9", 0, 0, "{\"c\":\"theme\",\"id\":9}", 20},
    {"非法 theme 负数 id -1", 0, 0, "{\"c\":\"theme\",\"id\":-1}", 21},
    {"非法 theme 浮点 id 1.5", 0, 0, "{\"c\":\"theme\",\"id\":1.5}", 22},
    {"非法 theme 布尔 id", 0, 0, "{\"c\":\"theme\",\"id\":true}", 23},
    {"非法 wx 温度超上界 99", 0, 0, "{\"c\":\"wx\",\"t\":99,\"wt\":\"\346\231\264\",\"city\":\"\344\270\212\346\265\267\",\"ts\":1764000000}", 60},
    {"非法 wx 温度超下界 -81", 0, 0, "{\"c\":\"wx\",\"t\":-81,\"wt\":\"\345\206\273\",\"city\":\"\346\274\240\346\262\263\",\"ts\":1764000000}", 61},
    {"非法 wx 超 24 字节 UTF-8", 0, 0, "{\"c\":\"wx\",\"t\":10,\"wt\":\"\344\270\200\344\272\214\344\270\211\345\233\233\344\272\224\345\205\255\344\270\203\345\205\253\344\271\235\",\"city\":\"\346\211\254\345\267\236\",\"ts\":1764000000}", 84},
    {"非法 wx 空天气文本", 0, 0, "{\"c\":\"wx\",\"t\":10,\"wt\":\"\",\"city\":\"\346\211\254\345\267\236\",\"ts\":1}", 48},
    {"非法 wx ts 为零", 0, 0, "{\"c\":\"wx\",\"t\":10,\"wt\":\"\346\231\264\",\"city\":\"\346\211\254\345\267\236\",\"ts\":0}", 51},
    {"非法 wx 缺少 wt 字段", 0, 0, "{\"c\":\"wx\",\"t\":10,\"city\":\"\346\211\254\345\267\236\",\"ts\":1764000000}", 49},
    {"非法 probe 尾部垃圾", 0, 0, "{\"c\":\"probe\"}TAIL", 17},
    {"非法 probe 内嵌 NUL", 0, 0, "{\"c\":\"probe\"}\000", 14},
    {"非法未知命令 unknown", 0, 0, "{\"c\":\"unknown\"}", 15},
};

static const unsigned int kUdpCtlCaseCount =
    sizeof(kUdpCtlCases) / sizeof(kUdpCtlCases[0]);

static const char kHbeatSampleJson[] = "{\"hb\":1,\"th\":0,\"fw\":\"1.5.0\",\"rssi\":-58,\"mode\":1}";

#endif /* PICO_FREERTOS_FIRMWARE_TESTS_GENERATED_UDP_PACKETS_DATA_H_ */
