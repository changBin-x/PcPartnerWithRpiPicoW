#ifndef PICO_FREERTOS_FIRMWARE_INCLUDE_ASSET_STORE_H_
#define PICO_FREERTOS_FIRMWARE_INCLUDE_ASSET_STORE_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* 一段只读二进制资源的视图。
 * data 指向的缓冲区生命周期与程序相同，调用方不得写入或释放。
 * 对 CA 证书，size 包含文件末尾的 NUL 字节，可以直接交给 mbedTLS。 */
typedef struct {
  const uint8_t* data;
  size_t size;
} AssetBlob;

/* 初始化资源访问。
 * 设备端：资源以 const 数据的形式链接进 Flash，本函数只做指针登记，恒成功。
 * 宿主端（单元测试）：按 PICO_ASSETS_DIR、assets/、../assets/、../../assets/、
 * pico_freertos_firmware/assets/ 的顺序查找，全部找不到时返回 false。 */
bool asset_store_init(void);

/* 中文字模表（14x14、4bpp、98 字节/字形，共 341 个字形）。
 * 调用 asset_store_init 成功前返回 NULL。 */
const AssetBlob* asset_store_font_cn(void);

/* 农历逐日数据表（magic "HKL1"）。
 * 调用 asset_store_init 成功前返回 NULL。 */
const AssetBlob* asset_store_lunar_table(void);

/* 离线城市表（magic "CTY1"）：353 个地级市中心坐标与中文简称。
 * 用于在没有可用定位 API 时，把公网 IP 的经纬度换算成中文城市名。
 * 调用 asset_store_init 成功前返回 NULL。 */
const AssetBlob* asset_store_city_table(void);

/* 高德地图 Web 服务根证书（PEM）。
 * 调用 asset_store_init 成功前返回 NULL。 */
const AssetBlob* asset_store_amap_root_ca(void);

/* 香港天文台根证书（PEM）。
 * 调用 asset_store_init 成功前返回 NULL。 */
const AssetBlob* asset_store_hko_root_ca(void);

/* 天气服务根证书（PEM，含 ISRG Root X1/X2、GTS Root R1/R4 与
 * DigiCert Global Root G2）。用于校验 api.open-meteo.com、apis.map.qq.com、
 * api.ip.sb 与 ipinfo.io 的 HTTPS 证书链；多放几张根证书是为了容忍 CA 轮换，
 * 每张约 1–2KB Flash，代价可以忽略。
 * 调用 asset_store_init 成功前返回 NULL。 */
const AssetBlob* asset_store_weather_root_ca(void);

#endif /* PICO_FREERTOS_FIRMWARE_INCLUDE_ASSET_STORE_H_ */
