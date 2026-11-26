/**
 * @file wifi_cred_store.h
 * @brief Sector 510 Wi-Fi 凭据持久化：整页打包解析、CRC-32 与安全擦写接口。
 */

#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_WIFI_CRED_STORE_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_WIFI_CRED_STORE_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/** @brief Wi-Fi 凭据扇区在 Flash 内的偏移（Sector 510，位于主题扇区前）。 */
#define kWifiCredFlashOffset 0x1FE000u

/** @brief 单页持久化记录字节数（与 RP2040 FLASH_PAGE_SIZE 一致）。 */
#define kWifiCredPageSize 256u

/** @brief IEEE 802.11 SSID 最大字节数（不含结尾 NUL）。 */
#define kWifiCredSsidMax 32u

/** @brief WPA2-PSK 密码最大字节数（不含结尾 NUL；0 表示开放网络）。 */
#define kWifiCredPskMax 63u

/** @brief 魔数：小端落盘为 "WFIC"。 */
#define kWifiCredMagic 0x43494657u

/** @brief 持久化布局版本号；改动字段布局时必须递增。 */
#define kWifiCredVersion 1u

/** @brief 内存态 Wi-Fi 凭据（NUL 结尾字符串）。 */
typedef struct {
  char ssid[kWifiCredSsidMax + 1u]; /**< Wi-Fi 名称（1..32 字节，NUL 结尾） */
  char psk[kWifiCredPskMax + 1u]; /**< Wi-Fi 密码（0..63 字节，NUL 结尾） */
} WifiCred;

/** @brief Flash 持久化写入/擦除结果码，每个错误码对应单一失败来源。 */
typedef enum {
  kWifiCredStorageOk = 0,        /**< 操作成功且回读校验一致 */
  kWifiCredStorageErrInvalidArg, /**< 入参非法（NULL/空 SSID/超长） */
  kWifiCredStorageErrRenderBusy, /**< 等待渲染窗口空闲超时 */
  kWifiCredStorageErrNoHeap, /**< 空闲堆低于安全阈值，未进入握手 */
  kWifiCredStorageErrEnterTimeout, /**< enter 握手超时：回调未执行 */
  kWifiCredStorageErrExitTimeout, /**< exit 握手超时：回调已执行但未通过回读 */
  kWifiCredStorageErrNoResources, /**< 避难执行资源不足，未动 Flash */
  kWifiCredStorageErrVerify,      /**< 回读与预期不一致 */
  kWifiCredStorageErrUnsupported, /**< 宿主机桩构建不支持物理 Flash 写擦 */
} WifiCredStorageResult;

/**
 * @brief 将 Wi-Fi 凭据打包为一页 256 字节带 CRC-32 校验的二进制页。
 *
 * @param cred 待打包凭据；SSID 长度须在 1..32 且 NUL 结尾，PSK 长度须在
 *             0..63 且 NUL 结尾。
 * @param page 输出页缓冲；校验失败时保证不写入任何字节。
 * @param size 输出缓冲字节数，须不少于 kWifiCredPageSize。
 * @return true 表示打包成功；false 表示入参非法或缓冲区过小。
 */
bool wifi_cred_pack(const WifiCred* cred, uint8_t* page, size_t size);

/**
 * @brief 从 256 字节原始页解析并校验 Wi-Fi 凭据。
 *
 * 依次校验魔数、版本、标志位、字段长度、CRC-32 与 NUL 终止符完整性。
 *
 * @param page     输入页缓冲。
 * @param size     输入缓冲字节数，须不少于 kWifiCredPageSize。
 * @param out_cred 输出凭据；仅在返回 true 时写入，失败时保持原值不变。
 * @return true 表示整页合法且解析成功；false 表示空白页或数据损坏。
 */
bool wifi_cred_parse(const uint8_t* page, size_t size, WifiCred* out_cred);

/**
 * @brief 从 Sector 510 读取并解析已保存的 Wi-Fi 凭据。
 *
 * 设备端从 XIP 映射地址读取整页并走 wifi_cred_parse() 校验；宿主机桩恒返回
 * false 且不修改 out_cred。
 *
 * @param out_cred 输出凭据；失败时保持原值不变。
 * @return true 表示存在有效凭据并已写入 out_cred；false 表示无有效凭据。
 */
bool wifi_cred_store_load(WifiCred* out_cred);

/**
 * @brief 将 Wi-Fi 凭据同步写入 Sector 510 并回读校验。
 *
 * 设备端先校验入参与剩余堆、等待刷屏空闲窗口（最长 200 ms），再经
 * flash_safe_execute() 擦除并烧录页，最后回读比对；宿主机桩返回
 * kWifiCredStorageErrUnsupported。
 *
 * @param cred 待持久化凭据。
 * @return WifiCredStorageResult 结果码。
 */
WifiCredStorageResult wifi_cred_store_save(const WifiCred* cred);

/**
 * @brief 擦除 Sector 510 已保存的 Wi-Fi 凭据并回读确认空白。
 *
 * 宿主机桩返回 kWifiCredStorageErrUnsupported。
 *
 * @return WifiCredStorageResult 结果码。
 */
WifiCredStorageResult wifi_cred_store_erase(void);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_WIFI_CRED_STORE_H_ */
