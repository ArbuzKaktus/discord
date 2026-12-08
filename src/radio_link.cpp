#include <RF24/RF24.h>

#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <iostream>
#include <string_view>
#include <thread>

namespace {
constexpr std::size_t transportSize = 188;
constexpr std::size_t headerSize = 4;
constexpr std::size_t payloadSize = 32;
constexpr std::size_t dataSize = payloadSize - headerSize;
constexpr std::size_t fragments = (transportSize + dataSize - 1) / dataSize;
constexpr std::uint8_t protocol = 0xA1;
constexpr std::uint8_t address[] = {'P', 'H', 'Y', 'S', '1'};
using Transport = std::array<std::uint8_t, transportSize>;
using Packet = std::array<std::uint8_t, payloadSize>;
using Clock = std::chrono::steady_clock;

volatile std::sig_atomic_t stopping = 0;
void stop(int) { stopping = 1; }

void transmit(RF24& radio) {
    radio.stopListening(address);
    Transport data{};
    std::uint16_t sequence = 0;
    unsigned sent = 0;
    unsigned dropped = 0;
    auto nextReport = Clock::now() + std::chrono::seconds(1);
    while (!stopping && std::cin.read(reinterpret_cast<char*>(data.data()), data.size())) {
        bool complete = true;
        for (std::size_t part = 0; part < fragments && !stopping; ++part) {
            Packet packet{};
            packet[0] = protocol;
            packet[1] = static_cast<std::uint8_t>(sequence >> 8);
            packet[2] = static_cast<std::uint8_t>(sequence);
            packet[3] = static_cast<std::uint8_t>(part);
            const auto offset = part * dataSize;
            std::copy_n(data.begin() + offset, std::min(dataSize, data.size() - offset),
                        packet.begin() + headerSize);
            if (!radio.write(packet.data(), packet.size())) {
                complete = false;
                break;
            }
        }
        ++sequence;
        complete ? ++sent : ++dropped;
        if (Clock::now() >= nextReport) {
            std::cerr << "packets TX: TS подтверждено " << sent << ", пропущено " << dropped << '\n';
            sent = dropped = 0;
            nextReport = Clock::now() + std::chrono::seconds(1);
        }
    }
}

void receive(RF24& radio) {
    radio.openReadingPipe(1, address);
    radio.startListening();
    Transport data{};
    std::uint16_t sequence = 0;
    std::size_t next = 0;
    unsigned received = 0;
    auto nextReport = Clock::now() + std::chrono::seconds(1);
    while (!stopping && std::cout) {
        if (!radio.available()) {
            std::this_thread::sleep_for(std::chrono::microseconds(150));
            continue;
        }
        Packet packet{};
        radio.read(packet.data(), packet.size());
        const auto part = packet[3];
        if (packet[0] != protocol || part >= fragments) continue;

        const auto incoming = static_cast<std::uint16_t>((packet[1] << 8) | packet[2]);
        if (part == 0) {
            sequence = incoming;
            next = 0;
        } else if (next == 0 || sequence != incoming) {
            continue;
        }
        if (part != next) {
            next = 0;
            continue;
        }
        const auto offset = part * dataSize;
        std::copy_n(packet.begin() + headerSize, std::min(dataSize, data.size() - offset),
                    data.begin() + offset);
        if (++next == fragments) {
            next = 0;
            if (data.front() != 0x47) continue;
            std::cout.write(reinterpret_cast<const char*>(data.data()), data.size()).flush();
            ++received;
        }
        if (Clock::now() >= nextReport) {
            std::cerr << "packets RX: собрано блоков TS " << received << '\n';
            received = 0;
            nextReport = Clock::now() + std::chrono::seconds(1);
        }
    }
    radio.stopListening();
}
}

int main(int argc, char** argv) {
    if (argc != 3) {
        std::cerr << "Usage: radio-link tx|rx CHANNEL\n";
        return 2;
    }
    const std::string_view mode(argv[1]);
    const std::string_view input(argv[2]);
    unsigned channel = 0;
    const auto parsed = std::from_chars(input.begin(), input.end(), channel);
    if ((mode != "tx" && mode != "rx") || parsed.ec != std::errc{} ||
        parsed.ptr != input.end() || channel < 1 || channel > 82) {
        std::cerr << "Invalid mode or channel\n";
        return 2;
    }
    std::signal(SIGINT, stop);
    std::signal(SIGTERM, stop);
    std::signal(SIGPIPE, SIG_IGN);
    std::ios::sync_with_stdio(false);

    RF24 radio(22, 0);
    if (!radio.begin()) {
        std::cerr << "RF24: не удалось открыть радиомодуль через SPI/GPIO\n";
        return 1;
    }
    radio.setChannel(static_cast<std::uint8_t>(channel));
    radio.setPALevel(RF24_PA_LOW);
    if (!radio.setDataRate(RF24_1MBPS)) {
        std::cerr << "RF24: не удалось выставить скорость 1 Мбит/с\n";
        return 1;
    }
    radio.setCRCLength(RF24_CRC_16);
    radio.setAutoAck(true);
    radio.setRetries(2, 3);
    radio.disableDynamicPayloads();
    radio.setPayloadSize(payloadSize);
    radio.flush_rx();
    radio.flush_tx();
    std::cerr << "radio RF24: канал " << channel << ", 1 Мбит/с\n";

    if (mode == "tx") transmit(radio);
    else receive(radio);
    radio.powerDown();
    return 0;
}
