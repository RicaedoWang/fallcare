#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
uart_ping.py —— 板端 UART 自证脚本（K230D / CanMV MicroPython）

目的
----
验证「板子 -> CH342K -> PC」这条上行链路（T-712）：
  1. GPIO48/49 配成 UART4 能不能通到 PC 的 COM 口
  2. 波特率 115200 / 921600 哪个能用
  3. 板子同时读回 RX，若收到自己发的字说明有回环

引脚依据（不是我猜的）
----
`ATk-DNK230D开发板IO引脚分配表.xlsx` 原文两行：
    D3 | GPIO48 | UART4_TXD | 连接至 CH342K 的 RXD1 引脚
    C3 | GPIO49 | UART4_RXD | 连接至 CH342K 的 TXD1 引脚
同一张表还写 GPIO38/39 = UART0 接 CH342K 的 RXD0/TXD0（A 口，系统控制台）。

⚠ 不要照抄官方 examples/03-Machine/uart1.py 的 pin3/4
    该表：GPIO3 = LCD RESET、GPIO4 = CSI2 摄像头 RESET。
    那组例程是给通用 K230 板写的，在 DNK230D 上会把 LCD 和摄像头的复位线
    当串口用。本脚本已移除该对照组。

怎么用
----
1. 把本文件整段贴进 CanMV IDE，点「运行到 RAM」（不要保存到 TF 卡）。
2. 脚本无限循环，每 20 秒换一档波特率，直到你点停止。
3. PC 端由我起监听，两边不用掐时间。

注意
----
- 不写 /sdcard 任何文件，不改 main.py，断电重启即复原。
- 只碰 UART4。UART0 是系统控制台，一个字节都不往里写。
"""

from machine import UART, FPIOA
import time

# ============ 配置区 ============
# 单个目标：CH342K B 口路径 -> UART4 -> GPIO48(TX) / GPIO49(RX)
TX_PIN = 48
RX_PIN = 49
PORT_NO = 4

# 每档波特率持续秒数。够长，PC 端 2~3 秒轮换一次必然能撞上。
DUR = 20
BAUDS = [115200, 921600]

# 每行发送间隔（秒）
INTERVAL = 0.5

# 无限循环，直到手动停止
REPEAT = True
# ================================


def make_uart(port_no, baud):
    """UART.UART4 这类常量名在不同固件里可能不一致，逐个试。"""
    for cand in ("UART%d" % port_no, "UART_%d" % port_no):
        v = getattr(UART, cand, None)
        if v is not None:
            return UART(v, baudrate=baud, bits=UART.EIGHTBITS,
                        parity=UART.PARITY_NONE, stop=UART.STOPBITS_ONE)
    raise RuntimeError("找不到 UART%d 端口常量" % port_no)


def main():
    fpioa = FPIOA()
    print("=" * 46)
    print("FallCare UART 上行链路自证")
    print("TX=GPIO%d  RX=GPIO%d  UART%d" % (TX_PIN, RX_PIN, PORT_NO))

    tx_fn = getattr(fpioa, "UART%d_TXD" % PORT_NO, None)
    rx_fn = getattr(fpioa, "UART%d_RXD" % PORT_NO, None)
    if tx_fn is None or rx_fn is None:
        print("!! 固件里没有 UART%d_TXD/RXD 常量，无法继续" % PORT_NO)
        print("   把这段 REPL 输出发我，我改用别的常量名")
        return

    try:
        fpioa.set_function(TX_PIN, tx_fn)
        fpioa.set_function(RX_PIN, rx_fn)
        print("FPIOA 绑定成功：pin%d->%s, pin%d->%s"
              % (TX_PIN, "UART%d_TXD" % PORT_NO, RX_PIN, "UART%d_RXD" % PORT_NO))
    except Exception as e:
        print("!! FPIOA 绑定失败: %s" % e)
        return

    rnd = 0
    while True:
        rnd += 1
        for baud in BAUDS:
            try:
                uart = make_uart(PORT_NO, baud)
            except Exception as e:
                print("!! UART 打开失败 @%d: %s" % (baud, e))
                continue

            print("")
            print("######## 第 %d 轮 @%d baud，持续 %d 秒 ########"
                  % (rnd, baud, DUR))

            t0 = time.time()
            n = 0
            rx_total = 0
            while time.time() - t0 < DUR:
                n += 1
                line = "FALLCARE-PING uart%d pin%d/%d baud%d r%d n=%d\n" % (
                    PORT_NO, TX_PIN, RX_PIN, baud, rnd, n)
                try:
                    uart.write(line)
                    if n % 10 == 1:
                        print("  -> 已发 %d 次" % n)
                except Exception as e:
                    print("  !! 写入失败: %s" % e)
                    break

                # 顺带读回：若板子有回环或对端回话，这里能看见
                try:
                    back = uart.read()
                    if back:
                        rx_total += len(back)
                        print("  <- 读回 %d 字节: %r" % (len(back), back[:60]))
                except Exception:
                    pass

                time.sleep(INTERVAL)

            print("  @%d 结束：发出 %d 次，读回 %d 字节" % (baud, n, rx_total))
            try:
                uart.deinit()
            except Exception:
                pass

        if not REPEAT:
            break

    print("=" * 46)
    print("全部结束。/sdcard 一个字节都没动，断电重启即复原。")


main()
