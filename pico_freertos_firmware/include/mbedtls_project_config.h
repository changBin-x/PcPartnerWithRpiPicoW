#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_MBEDTLS_PROJECT_CONFIG_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_MBEDTLS_PROJECT_CONFIG_H_

/* 本工程的 mbedTLS 裁剪配置（对应 -DMBEDTLS_CONFIG_FILE=...）。
 *
 * 只保留「TLS 1.2 客户端 + X.509 证书校验」这一条路径所需的最小特性集：
 * 高德天气接口只需要一次短小的 HTTPS GET，多余的算法、服务端支持、
 * 基于 socket 的传输层都会白白占用 Flash 与 RAM。
 *
 * 与 SDK 自带 pico_mbedtls_config.h 的区别在于本文件**不** #include
 * "mbedtls_config.h"：mbedTLS 3.6 已把该文件移入 include/mbedtls/ 子目录，
 * SDK 的转发写法在本机工具链上会直接找不到头文件。 */

/* 部分 mbedTLS 源文件使用 INT_MAX 却没有自行包含 limits.h。 */
#include <limits.h>

/* ------------------------------------------------------------------ */
/* 熵源：RP2040 通过 ROSC 采样提供硬件随机数，没有 /dev/urandom。 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_NO_PLATFORM_ENTROPY
#define MBEDTLS_ENTROPY_HARDWARE_ALT

/* ------------------------------------------------------------------ */
/* 时间：RP2040 没有电池供电的 RTC，证书有效期校验必须由 NTP 注入的时间
 * 提供。PLATFORM_TIME_ALT 允许运行时用 mbedtls_platform_set_time 替换取
 * 时间函数，避免直接依赖 newlib 的 time()（上电后是 1970 年，会让所有证书
 * 都被判为「尚未生效」）。 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_HAVE_TIME
/* HAVE_TIME 只保证 mbedTLS 拿得到「现在几点」，证书与 CRL 的生效/过期判定
 * 另由 HAVE_TIME_DATE 控制——不定义它，x509_crt.c 里那几处时间比较会被整段
 * 编译掉，一张早已过期的证书也会被当成有效。对走公网的 HTTPS 客户端来说这
 * 是实打实的安全缺口，必须打开。 */
#define MBEDTLS_HAVE_TIME_DATE
#define MBEDTLS_PLATFORM_C
#define MBEDTLS_PLATFORM_TIME_ALT
/* PSA 的时间戳同样要走应用侧实现（mbedtls_ms_time），裸机上没有 POSIX
 * clock_gettime，不定义它 platform_util.c 会直接 #error。 */
#define MBEDTLS_PLATFORM_MS_TIME_ALT

/* ------------------------------------------------------------------ */
/* TLS 协议栈：只做客户端，只支持 TLS 1.2。 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_SSL_PROTO_TLS1_2
#define MBEDTLS_SSL_CLI_C
#define MBEDTLS_SSL_TLS_C
#define MBEDTLS_SSL_SERVER_NAME_INDICATION

/* 收发缓冲直接嵌入 ssl_context，是本模块最大的两块固定内存。响应体只有
 * 一两百字节的 JSON，2048 字节的发送缓冲已经足够放完整个请求头。
 *
 * 接收缓冲不能再按“响应体很小”来估：TLS 握手时服务器会把整条证书链塞进
 * Certificate 消息，两张证书约 3KB，带上交叉签名的根证书可到 4.5KB。原来
 * 的 4096 在这种链上会以 MBEDTLS_ERR_SSL_BUFFER_TOO_SMALL 握手失败，表现
 * 与证书不受信任完全一样。6144 覆盖常见的 2~3 张链，只多占 2KB SRAM。 */
#define MBEDTLS_SSL_OUT_CONTENT_LEN 2048
#define MBEDTLS_SSL_IN_CONTENT_LEN 6144

/* ------------------------------------------------------------------ */
/* 密钥交换：高德证书链使用 ECDSA/RSA 签名，两者都要支持。 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_KEY_EXCHANGE_ECDHE_ECDSA_ENABLED
#define MBEDTLS_KEY_EXCHANGE_ECDHE_RSA_ENABLED
#define MBEDTLS_ECDH_C
#define MBEDTLS_ECDSA_C
#define MBEDTLS_ECP_C
#define MBEDTLS_ECP_DP_SECP256R1_ENABLED
#define MBEDTLS_ECP_DP_SECP384R1_ENABLED
/* NIST 曲线的快速模约减。mbedTLS 默认配置里是开的，但本工程完全自定义
 * 裁剪配置、不 include 默认头，必须显式打开；否则 P-256/P-384 的点乘与
 * 验签在 RP2040 上会慢数倍（实测 TLS 握手 27 秒）。 */
#define MBEDTLS_ECP_NIST_OPTIM

/* ------------------------------------------------------------------ */
/* 对称算法 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_AES_C
#define MBEDTLS_CIPHER_C
#define MBEDTLS_CIPHER_MODE_CBC
#define MBEDTLS_GCM_C
/* 用更小的 AES 查表，换回约 9KB RAM；性能对每 30 分钟一次的请求无所谓。 */
#define MBEDTLS_AES_FEWER_TABLES

/* ------------------------------------------------------------------ */
/* 摘要算法 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_MD_C
/* 高德根证书包里混着一份 2006 年签发的 GlobalSign Root CA - R2，其签名
 * 算法是 sha1WithRSAEncryption。mbedtls 用 MBEDTLS_MD_CAN_SHA1 控制
 * oid.c 中该 OID 的登记，未开启时该证书会以“未知签名算法”解析失败，
 * mbedtls_x509_crt_parse() 返回 1（部分失败的证书张数）而被误判为整体
 * 失败。开启 SHA-1 只多花约 2KB Flash，且仅用于解析证书字段，不参与
 * TLS 握手协商。 */
#define MBEDTLS_SHA1_C
#define MBEDTLS_SHA224_C
#define MBEDTLS_SHA256_C
#define MBEDTLS_SHA512_C
/* mbedTLS 3.6 把 SHA-384 从 SHA-512 里拆成了独立模块（sha384.c），
 * MBEDTLS_SHA512_C 不再隐含 MBEDTLS_SHA384_C。缺了它，
 * config_adjust_legacy_crypto.h 不会定义 MBEDTLS_MD_CAN_SHA384，
 * oid.c 里 ecdsa-with-SHA384 / sha384WithRSAEncryption 两个签名算法就不会
 * 注册，所有 SHA-384 签名的证书都会在 mbedtls_x509_crt_parse() 里失败。
 * 实测后果：天气根证书包 5 张里正好 3 张报解析失败（ISRG X2、GTS R4、
 * GTS R1），初始化返回“部分失败”后天气任务永远卡在重试循环。
 * 两个模块都开，SHA-384 才能用。 */
#define MBEDTLS_SHA384_C
#define MBEDTLS_SHA256_SMALLER

/* ------------------------------------------------------------------ */
/* 证书与公钥 */
/* ------------------------------------------------------------------ */
#define MBEDTLS_X509_USE_C
#define MBEDTLS_X509_CRT_PARSE_C
#define MBEDTLS_PEM_PARSE_C
#define MBEDTLS_BASE64_C
#define MBEDTLS_BIGNUM_C
#define MBEDTLS_ASN1_PARSE_C
#define MBEDTLS_ASN1_WRITE_C
#define MBEDTLS_OID_C
#define MBEDTLS_PK_C
#define MBEDTLS_PK_PARSE_C
#define MBEDTLS_RSA_C
#define MBEDTLS_PKCS1_V15
/* RSA-PSS（RSASSA-PSS）签名验证。公网 CA 近两年开始把叶子证书与中间证书
 * 换成 PSS 签名，只保留 PKCS#1 v1.5 时这类证书会在
 * mbedtls_x509_crt_verify() 里报“签名算法不支持”，表现为握手阶段直接失败。
 * 该宏只增加验签分支，约 2KB Flash，不改变已有 v1.5 路径。 */
#define MBEDTLS_PKCS1_V21

/* ------------------------------------------------------------------ */
/* 随机数生成器（TLS 的 nonce / 密钥材料都由它产出） */
/* ------------------------------------------------------------------ */
#define MBEDTLS_CTR_DRBG_C
#define MBEDTLS_ENTROPY_C

/* 把错误码翻译成可读字符串，串口排障时省很多时间。 */
#define MBEDTLS_ERROR_C

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_MBEDTLS_PROJECT_CONFIG_H_ */
