#pragma once

#include <string_view>

#include "device_state.h"

namespace dualeye {
using std::string_view;

// Same wire vocabulary as DualEye's Eye_UART.cpp and the controller-link branch.
inline string_view State(DeviceState state) {
    switch (state) {
        case kDeviceStateListening: return "LISTENING";
        case kDeviceStateSpeaking: return "SPEAKING";
        case kDeviceStateFatalError: return "SLEEPING";
        case kDeviceStateNotifying: return "HAPPY";
        case kDeviceStateIdle:
        case kDeviceStateUnknown: return "IDLE";
        default: return "THINKING";
    }
}

inline string_view Request(string_view name) {
    if (name == "eye_blink") return "BLINK";
    if (name == "eye_idle") return "IDLE";
    if (name == "eye_listening") return "LISTENING";
    if (name == "eye_thinking") return "THINKING";
    if (name == "eye_speaking") return "SPEAKING";
    if (name == "eye_happy") return "HAPPY";
    if (name == "eye_sad") return "SAD";
    if (name == "eye_angry") return "ANGRY";
    if (name == "eye_surprised") return "SURPRISED";
    if (name == "eye_sleeping") return "SLEEPING";
    return {};
}

inline string_view Emotion(string_view name) {
    if (name == "happy" || name == "laughing" || name == "funny" || name == "silly" ||
        name == "delicious" || name == "loving" || name == "kissy") return "HAPPY";
    if (name == "sad" || name == "crying") return "SAD";
    if (name == "angry") return "ANGRY";
    if (name == "surprised" || name == "shocked" || name == "embarrassed") return "SURPRISED";
    if (name == "thinking" || name == "confused") return "THINKING";
    if (name == "sleepy") return "SLEEPING";
    return "SPEAKING";
}

class LineReader {
public:
    // The returned view remains valid until the next byte arrives.
    string_view Push(char byte) {
        if (byte == '\n') {
            string_view line(buffer_, overflow_ ? 0 : length_);
            length_ = 0;
            overflow_ = false;
            return line;
        }
        if (byte != '\r') {
            if (length_ < sizeof(buffer_)) {
                buffer_[length_++] = byte;
            } else {
                overflow_ = true;
            }
        }
        return {};
    }

private:
    char buffer_[63];
    size_t length_ = 0;
    bool overflow_ = false;
};
}  // namespace dualeye
