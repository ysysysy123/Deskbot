#pragma once

#include <atomic>
#include <cstdio>

#include <driver/uart.h>
#include <esp_log.h>
#include <esp_timer.h>

#include "application.h"
#include "eye_protocol.h"
#include "led/led.h"

namespace dualeye {
// Use the board's otherwise unused status indicator hook. Only the worker touches UART1.
class EyeUartLink final : public Led {
public:
    static EyeUartLink& Instance() {
        static EyeUartLink link;
        return link;
    }

    void Start() {
        uart_config_t cfg{};
        cfg.baud_rate = 115200;
        cfg.data_bits = UART_DATA_8_BITS;
        cfg.parity = UART_PARITY_DISABLE;
        cfg.stop_bits = UART_STOP_BITS_1;
        cfg.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
        cfg.source_clk = UART_SCLK_DEFAULT;
        // J2-2 (TX) -> P2-9, J2-1 (RX) <- P2-10. Leave the USB console alone.
        if (uart_is_driver_installed(kPort) || uart_param_config(kPort, &cfg) != ESP_OK ||
            uart_set_pin(kPort, 10, 11, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE) != ESP_OK ||
            uart_driver_install(kPort, 256, 256, 0, nullptr, 0) != ESP_OK) {
            ESP_LOGW(kTag, "UART1 unavailable");
            return;
        }
        if (xTaskCreate([](void*) { Instance().Run(); }, "dualeye", 3072, nullptr, 3, nullptr)
            != pdPASS) {
            uart_driver_delete(kPort);
            ESP_LOGW(kTag, "Worker unavailable");
        }
    }

    void OnStateChanged() override {
        desired_ = State(Application::GetInstance().GetDeviceState()).data();
    }

    // llm.emotion can arrive before tts.start. Keep explicit eye requests separate
    // from the underlying device state so the next transition cannot erase them.
    bool SetEmotion(string_view emotion) {
        const auto action = Request(emotion);
        if (!action.empty()) {
            pending_ = action.data();
            return true;
        }
        const auto state = Emotion(emotion);
        if (state != "SPEAKING") pending_ = state.data();
        return false;
    }

    void RequestTest() { test_ = true; }

private:
    static constexpr auto kPort = UART_NUM_1;
    static constexpr auto kTag = "EyeUart";
    // Only pointers to static string literals are published.
    std::atomic<const char*> desired_{"THINKING"};
    std::atomic<const char*> pending_{nullptr};
    std::atomic<bool> test_{false};

    static void Send(string_view command) {
        if (uart_write_bytes(kPort, command.data(), command.size()) !=
            static_cast<int>(command.size())) {
            ESP_LOGW(kTag, "TX failed");
        }
    }

    void Run() {
        ESP_LOGI(kTag, "UART1 TX10 RX11 115200 8N1");
        LineReader parser;
        string_view sent;
        int64_t next_ping = 0, retry = 0, show_until = 0;
        string_view expression;
        bool blink = false;
        bool linked = false, awaiting_pong = false, confirmed = false;
        while (true) {
            char byte;
            const bool received = uart_read_bytes(kPort, &byte, 1, pdMS_TO_TICKS(100)) == 1;
            const auto now = esp_timer_get_time() / 1000;
            const auto line = received ? parser.Push(byte) : string_view{};
            const bool test = test_.exchange(false);
            const char* requested = pending_.exchange(nullptr);
            if (test || requested) {
                expression = test ? "HAPPY" : requested;
                blink = test || expression == "BLINK";
                if (expression == "BLINK") expression = {};
                show_until = now + (test ? 1800 : 2600);
            }
            if (line == "READY EYE_UART_V1" || test || requested) {
                next_ping = 0;
                linked = false;
                awaiting_pong = false;
                sent = {};
            }
            if (line == "PONG 1" && awaiting_pong) {
                if (!linked) ESP_LOGI(kTag, "RX PONG 1");
                linked = true;
                awaiting_pong = false;
                next_ping = now + 30000;
                if (blink && now < show_until) Send("BLINK\n");
                blink = false;
            } else if (line == "OK BLINK") {
                ESP_LOGI(kTag, "RX OK BLINK");
            } else if (line.starts_with("OK STATE ") && line.substr(9) == sent && !sent.empty()) {
                confirmed = true;
                ESP_LOGI(kTag, "RX OK STATE %s", sent.data());
            }
            if (now >= next_ping) {
                if (awaiting_pong && linked) {
                    ESP_LOGW(kTag, "PONG timeout");
                    linked = false;
                    sent = {};
                }
                Send("PING\n");
                awaiting_pong = true;
                next_ping = now + 3000;
            }
            const string_view target =
                now < show_until && !expression.empty() ? expression : string_view(desired_.load());
            if (linked && (target != sent || (!confirmed && now >= retry))) {
                char command[32];
                snprintf(command, sizeof(command), "STATE %s\n", target.data());
                Send(command);
                sent = target;
                confirmed = false;
                retry = now + 1000;
            }
        }
    }
};
}  // namespace dualeye
