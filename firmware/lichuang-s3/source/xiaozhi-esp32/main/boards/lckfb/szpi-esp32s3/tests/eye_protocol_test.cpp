#include "../eye_protocol.h"

#include <cassert>

int main() {
    using namespace dualeye;
    assert(State(kDeviceStateStarting) == "THINKING");
    assert(State(kDeviceStateListening) == "LISTENING");
    assert(State(kDeviceStateSpeaking) == "SPEAKING");
    assert(State(kDeviceStateIdle) == "IDLE");
    assert(State(kDeviceStateNotifying) == "HAPPY");
    assert(Emotion("laughing") == "HAPPY");
    assert(Emotion("crying") == "SAD");
    assert(Emotion("angry") == "ANGRY");
    assert(Emotion("shocked") == "SURPRISED");
    assert(Emotion("sleepy") == "SLEEPING");
    assert(Emotion("unknown") == "SPEAKING");
    assert(Request("eye_blink") == "BLINK");
    assert(Request("eye_sleeping") == "SLEEPING");
    assert(Request("eye_happy") == "HAPPY");
    assert(Request("eye_happy\nBLINK").empty());
    assert(Request("neutral").empty());
    LineReader parser;
    int lines = 0;
    auto feed = [&](const char* data) {
        for (; *data; ++data) {
            auto line = parser.Push(*data);
            if (!line.empty()) {
                assert(line == (lines == 0 ? "PONG 1" : "OK STATE LISTENING"));
                ++lines;
            }
        }
    };
    feed("PO");
    feed("NG 1\r\n\n");
    for (int i = 0; i < 80; ++i) feed("x");
    feed("PONG 1\nOK STATE LISTENING\n");
    assert(lines == 2);
}
