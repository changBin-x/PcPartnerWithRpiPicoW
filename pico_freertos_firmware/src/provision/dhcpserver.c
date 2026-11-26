/**
 * @file dhcpserver.c
 * @brief SoftAP DHCP Server 实现（UDP 67 端口，租约池 192.168.4.16..23）。
 */

#include "dhcpserver.h"

#if defined(PICO_ON_DEVICE) && PICO_ON_DEVICE

#include <stddef.h>
#include <string.h>

#include "lwip/ip.h"
#include "lwip/pbuf.h"
#include "lwip/udp.h"
#include "pico/cyw43_arch.h"

/** @brief RFC 2131 DHCP 报文常量与选项号。 */
enum {
  kDhcpServerPort = 67,      /**< DHCP 服务端监听端口 */
  kDhcpClientPort = 68,      /**< DHCP 客户端接收端口 */
  kDhcpBootRequest = 1,      /**< BOOTP 请求方向 */
  kDhcpBootReply = 2,        /**< BOOTP 应答方向 */
  kDhcpHtypeEthernet = 1,    /**< 以太网硬件类型 */
  kDhcpHlenEthernet = 6,     /**< 以太网 MAC 长度 */
  kDhcpBaseIpLastOctet = 16, /**< 租约池起始末段（192.168.4.16..23） */
  kDhcpLeaseTimeSeconds = 86400u, /**< 租约时长（24 小时，单位秒） */
  kDhcpTypeDiscover = 1,          /**< DHCPDISCOVER */
  kDhcpTypeOffer = 2,             /**< DHCPOFFER */
  kDhcpTypeRequest = 3,           /**< DHCPREQUEST */
  kDhcpTypeAck = 5,               /**< DHCPACK */
  kDhcpOptSubnetMask = 1,         /**< 选项 1：子网掩码 */
  kDhcpOptRouter = 3,             /**< 选项 3：默认网关 */
  kDhcpOptDns = 6,                /**< 选项 6：DNS 服务器 */
  kDhcpOptLeaseTime = 51,         /**< 选项 51：IP 租约时长 */
  kDhcpOptMsgType = 53,           /**< 选项 53：DHCP 消息类型 */
  kDhcpOptServerId = 54,          /**< 选项 54：DHCP 服务端标识 */
  kDhcpOptEnd = 255,              /**< 选项 255：选项区结束标记 */
};

/** @brief RFC 2131 DHCP 固定头部与 312 字节选项区布局。 */
typedef struct {
  uint8_t op;           /**< 报文操作码（请求=1，应答=2） */
  uint8_t htype;        /**< 硬件地址类型（以太网=1） */
  uint8_t hlen;         /**< 硬件地址长度（MAC=6） */
  uint8_t hops;         /**< 中继跳数 */
  uint32_t xid;         /**< 事务 ID */
  uint16_t secs;        /**< 客户端启动耗时（秒） */
  uint16_t flags;       /**< 标志位 */
  uint8_t ciaddr[4];    /**< 客户端已有 IP */
  uint8_t yiaddr[4];    /**< 服务端分配给客户端的 IP */
  uint8_t siaddr[4];    /**< 下一跳服务端 IP */
  uint8_t giaddr[4];    /**< 中继代理 IP */
  uint8_t chaddr[16];   /**< 客户端硬件地址 */
  uint8_t sname[64];    /**< 可选服务端主机名 */
  uint8_t file[128];    /**< 可选启动文件名 */
  uint8_t options[312]; /**< Magic Cookie（4 字节）+ TLV 选项区 */
} DhcpMsg;

_Static_assert(offsetof(DhcpMsg, options) == 236u,
               "DhcpMsg.options 偏移必须符合 RFC 2131（236 字节）");
_Static_assert(sizeof(DhcpMsg) == 548u, "DhcpMsg 总长必须为 548 字节");

/**
 * @brief 在有界 TLV 选项区中查找指定选项号。
 *
 * 严格校验长度与边界，跳过 0（Pad）并在 255（End）或截断处安全停止。
 *
 * @param opt       指向 Magic Cookie 之后的选项起始字节。
 * @param opt_bytes 选项区有效字节数。
 * @param cmd       待查找选项号。
 * @return 找到时返回指向该选项首字节（类型字节）的指针；否则返回 NULL。
 */
static uint8_t* opt_find(uint8_t* opt, size_t opt_bytes, uint8_t cmd) {
  size_t i = 0u;
  while (i < opt_bytes && opt[i] != kDhcpOptEnd) {
    if (opt[i] == 0u) {
      ++i;
      continue;
    }
    if (i + 1u >= opt_bytes) {
      return NULL;
    }
    const size_t opt_len = opt[i + 1u];
    if (i + 2u + opt_len > opt_bytes) {
      return NULL;
    }
    if (opt[i] == cmd) {
      return &opt[i];
    }
    i += 2u + opt_len;
  }
  return NULL;
}

/** @brief 向应答选项区追加一个 TLV 字段（调用方保证剩余空间充足）。 */
static void opt_write_bytes(uint8_t** opt, uint8_t cmd, int n,
                            const void* data) {
  uint8_t* p = *opt;
  *p++ = cmd;
  *p++ = (uint8_t)n;
  memcpy(p, data, (size_t)n);
  *opt = p + n;
}

/** @brief 向应答选项区追加单字节 TLV 字段。 */
static void opt_write_u8(uint8_t** opt, uint8_t cmd, uint8_t val) {
  opt_write_bytes(opt, cmd, 1, &val);
}

/** @brief 向应答选项区追加大端 32 位无符号整数 TLV 字段。 */
static void opt_write_u32(uint8_t** opt, uint8_t cmd, uint32_t val) {
  uint8_t buf[4] = {
      (uint8_t)(val >> 24),
      (uint8_t)(val >> 16),
      (uint8_t)(val >> 8),
      (uint8_t)val,
  };
  opt_write_bytes(opt, cmd, 4, buf);
}

/** @brief lwIP raw UDP 67 端口收包回调：响应 DISCOVER/REQUEST。 */
static void dhcp_server_recv(void* arg, struct udp_pcb* pcb, struct pbuf* p,
                             const ip_addr_t* src_addr, u16_t src_port) {
  (void)src_addr;
  (void)src_port;
  dhcp_server_t* d = (dhcp_server_t*)arg;
  if (p == NULL) {
    return;
  }
  if (d == NULL) {
    pbuf_free(p);
    return;
  }

  const size_t min_len = offsetof(DhcpMsg, options) + 4u;
  if (p->tot_len < min_len) {
    pbuf_free(p);
    return;
  }

  /* lwIP raw UDP 回调在 lwIP tcpip 上下文中严格串行执行，使用静态缓冲可
   * 避免在协议栈线程上分配 ~550 字节栈帧，且不存在并发重入竞争。 */
  static DhcpMsg msg;
  memset(&msg, 0, sizeof(msg));
  const u16_t copied = pbuf_copy_partial(p, &msg, (u16_t)sizeof(msg), 0);
  pbuf_free(p);

  if ((size_t)copied < min_len || msg.op != kDhcpBootRequest ||
      msg.htype != kDhcpHtypeEthernet || msg.hlen != kDhcpHlenEthernet) {
    return;
  }

  /* 拒绝全零客户端 MAC，防止污染租约表空槽判定。 */
  static const uint8_t kZeroMac[6] = {0};
  if (memcmp(msg.chaddr, kZeroMac, 6) == 0) {
    return;
  }

  /* 校验 RFC 2131 Magic Cookie：0x63 0x82 0x53 0x63。 */
  if (msg.options[0] != 0x63u || msg.options[1] != 0x82u ||
      msg.options[2] != 0x53u || msg.options[3] != 0x63u) {
    return;
  }

  size_t opt_bytes = (size_t)copied - min_len;
  if (opt_bytes > sizeof(msg.options) - 4u) {
    opt_bytes = sizeof(msg.options) - 4u;
  }

  uint8_t* opt = msg.options + 4;
  uint8_t* msg_type_opt = opt_find(opt, opt_bytes, kDhcpOptMsgType);
  /* RFC 2132 规定选项 53（Message Type）长度必须恰好为 1 字节。 */
  if (msg_type_opt == NULL || msg_type_opt[1] != 1u) {
    return;
  }

  uint8_t reply_type = 0u;
  const uint8_t req_type = msg_type_opt[2];
  if (req_type == kDhcpTypeDiscover) {
    reply_type = kDhcpTypeOffer;
  } else if (req_type == kDhcpTypeRequest) {
    reply_type = kDhcpTypeAck;
  } else {
    return;
  }

  /* 先复用该 MAC 已有槽位，否则取首个空槽；满池时回绕覆盖槽位 0。 */
  int yi = -1;
  for (int i = 0; i < kDhcpServerMaxLeases; ++i) {
    if (memcmp(d->lease[i].mac, msg.chaddr, 6) == 0) {
      yi = i;
      break;
    }
    if (yi < 0 && memcmp(d->lease[i].mac, kZeroMac, 6) == 0) {
      yi = i;
    }
  }
  if (yi < 0) {
    yi = 0;
  }
  memcpy(d->lease[yi].mac, msg.chaddr, 6);

  /* 按 RFC 2131 清理应答报文中的请求残留字段。 */
  msg.op = kDhcpBootReply;
  msg.hops = 0u;
  msg.secs = 0u;
  if (reply_type == kDhcpTypeOffer) {
    memset(msg.ciaddr, 0, sizeof(msg.ciaddr));
  }
  memset(msg.siaddr, 0, sizeof(msg.siaddr));
  memset(msg.sname, 0, sizeof(msg.sname));
  memset(msg.file, 0, sizeof(msg.file));
  memcpy(msg.yiaddr, &d->ip.addr, 4);
  msg.yiaddr[3] = (uint8_t)(kDhcpBaseIpLastOctet + yi);

  /* 以下写入 7 个选项共 34 字节（加 4 字节 Magic Cookie 共 38 <= 312）。 */
  uint8_t* w = msg.options + 4;
  opt_write_u8(&w, kDhcpOptMsgType, reply_type);
  opt_write_bytes(&w, kDhcpOptServerId, 4, &d->ip.addr);
  opt_write_bytes(&w, kDhcpOptSubnetMask, 4, &d->nm.addr);
  opt_write_bytes(&w, kDhcpOptRouter, 4, &d->ip.addr);
  opt_write_bytes(&w, kDhcpOptDns, 4, &d->ip.addr);
  opt_write_u32(&w, kDhcpOptLeaseTime, kDhcpLeaseTimeSeconds);
  *w++ = kDhcpOptEnd;

  const size_t out_len = (size_t)(w - (uint8_t*)&msg);
  struct pbuf* out = pbuf_alloc(PBUF_TRANSPORT, (u16_t)out_len, PBUF_RAM);
  if (out != NULL) {
    memcpy(out->payload, &msg, out_len);
    struct netif* nif = ip_current_netif();
    if (nif != NULL) {
      (void)udp_sendto_if(pcb, out, IP_ADDR_BROADCAST, kDhcpClientPort, nif);
    } else {
      (void)udp_sendto(pcb, out, IP_ADDR_BROADCAST, kDhcpClientPort);
    }
    pbuf_free(out);
  }
}

void dhcp_server_init(dhcp_server_t* d, const ip_addr_t* ip,
                      const ip_addr_t* netmask) {
  if (d == NULL || ip == NULL || netmask == NULL) {
    return;
  }
  memset(d, 0, sizeof(*d));
  ip4_addr_copy(d->ip, *ip_2_ip4(ip));
  ip4_addr_copy(d->nm, *ip_2_ip4(netmask));

  cyw43_arch_lwip_begin();
  d->udp = udp_new();
  if (d->udp != NULL) {
    if (udp_bind(d->udp, IP_ADDR_ANY, kDhcpServerPort) == ERR_OK) {
      udp_recv(d->udp, dhcp_server_recv, d);
    } else {
      udp_remove(d->udp);
      d->udp = NULL;
    }
  }
  cyw43_arch_lwip_end();
}

void dhcp_server_deinit(dhcp_server_t* d) {
  if (d == NULL) {
    return;
  }
  cyw43_arch_lwip_begin();
  if (d->udp != NULL) {
    udp_remove(d->udp);
    d->udp = NULL;
  }
  cyw43_arch_lwip_end();
}

#endif /* defined(PICO_ON_DEVICE) && PICO_ON_DEVICE */
