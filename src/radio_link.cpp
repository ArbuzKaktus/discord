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
#include <vector>
#include <zlib.h>

namespace {
constexpr std::size_t payloadSize = 32;
constexpr std::size_t headerSize = 5;
constexpr std::size_t dataSize = payloadSize - headerSize;
constexpr std::size_t frameHeader = 25;  // big-endian size, CRC32, IDR flag, TX and capture timestamps (ms)
constexpr std::size_t maxFrame = 1024 * 1024;
constexpr std::uint8_t protocol = 0xA4;
constexpr std::uint8_t address[] = {'P', 'H', 'Y', 'S', '1'};
using Packet = std::array<std::uint8_t, payloadSize>;
using Clock = std::chrono::steady_clock;

volatile std::sig_atomic_t stopping = 0;
void stop(int) { stopping = 1; }

std::uint32_t read32(const std::uint8_t* p) {
    std::uint32_t n = 0;
    for (unsigned i = 0; i < 4; ++i) n = (n << 8) | p[i];
    return n;
}

void transmit(RF24& radio) {
    radio.stopListening(address);
    std::vector<std::uint8_t> frame;
    std::array<std::uint8_t, frameHeader> header{};
    std::uint16_t sequence = 0;
    unsigned sent = 0, dropped = 0;
    auto nextReport = Clock::now() + std::chrono::seconds(1);
    while (!stopping && std::cin.read(reinterpret_cast<char*>(header.data()), header.size())) {
        const auto size = read32(header.data());
        if (!size || size > maxFrame || header[8] > 1) {
            std::cerr << "Некорректный заголовок кадра TX\n";
            break;
        }
        frame.resize(frameHeader + size);
        std::copy(header.begin(), header.end(), frame.begin());
        if (!std::cin.read(reinterpret_cast<char*>(frame.data() + frameHeader), size)) break;
        const auto started = Clock::now();
        bool complete = true;
        for (std::size_t offset = 0; offset < frame.size() && !stopping; offset += dataSize) {
            const auto part = offset / dataSize;
            Packet packet{protocol, static_cast<std::uint8_t>(sequence >> 8),
                          static_cast<std::uint8_t>(sequence), static_cast<std::uint8_t>(part >> 8),
                          static_cast<std::uint8_t>(part)};
            std::copy_n(frame.data() + offset, std::min(dataSize, frame.size() - offset),
                        packet.begin() + headerSize);
            if (Clock::now() - started > std::chrono::milliseconds(240) ||
                !radio.writeFast(packet.data(), packet.size())) {
                complete = false;
                break;
            }
        }
        const bool drained = radio.txStandBy();
        complete = complete && drained;
        std::cout.put(complete ? 1 : 0).flush();  // one credit per completed frame
        ++sequence;
        complete ? ++sent : ++dropped;
        if (Clock::now() >= nextReport) {
            std::cerr << "packets TX: кадров подтверждено " << sent << ", пропущено " << dropped << '\n';
            sent = dropped = 0;
            nextReport = Clock::now() + std::chrono::seconds(1);
        }
    }
}

void receive(RF24& radio) {
    radio.openReadingPipe(1, address);
    radio.startListening();
    std::vector<std::uint8_t> frame;
    std::size_t size = 0;
    std::uint16_t sequence = 0, expectedFrame = 0;
    std::uint32_t checksum = 0;
    unsigned nextPart = 0, received = 0, skipped = 0;
    bool synced = false, idr = false;
    std::array<std::uint8_t, frameHeader> header{};
    auto nextReport = Clock::now() + std::chrono::seconds(1);
    while (!stopping && std::cout) {
        if (!radio.available()) {
            std::this_thread::sleep_for(std::chrono::microseconds(50));
            continue;
        }
        Packet packet{};
        radio.read(packet.data(), packet.size());
        if (packet[0] != protocol) continue;
        const auto incoming = static_cast<std::uint16_t>((packet[1] << 8) | packet[2]);
        const unsigned part = (packet[3] << 8) | packet[4];
        auto data = packet.data() + headerSize;
        std::size_t available = dataSize;
        if (part == 0) {
            if (nextPart || expectedFrame != incoming) synced = false;
            sequence = incoming;
            nextPart = 0;
            frame.clear();
            size = read32(data);
            if (!size || size > maxFrame || data[8] > 1) {
                synced = false;
                continue;
            }
            std::copy_n(data, frameHeader, header.begin());
            checksum = read32(data + 4);
            idr = data[8] == 1;
            data += frameHeader;
            available -= frameHeader;
        } else if (part != nextPart || incoming != sequence) {
            synced = false;
            nextPart = 0;
            continue;
        }
        frame.insert(frame.end(), data, data + std::min(available, size - frame.size()));
        ++nextPart;
        if (frame.size() != size) continue;
        nextPart = 0;
        expectedFrame = static_cast<std::uint16_t>(sequence + 1);
        synced = (idr || synced) && crc32(0, frame.data(), size) == checksum;
        if (synced) {
            std::cout.write(reinterpret_cast<const char*>(header.data()), header.size());
            std::cout.write(reinterpret_cast<const char*>(frame.data()), size).flush();
            ++received;
        } else {
            ++skipped;
        }
        if (Clock::now() >= nextReport) {
            std::cerr << "packets RX: кадров передано декодеру " << received
                      << ", целых по длине кадров отброшено " << skipped << '\n';
            received = skipped = 0;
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
    if (!radio.setDataRate(RF24_2MBPS)) {
        std::cerr << "RF24: не удалось выставить скорость 2 Мбит/с\n";
        return 1;
    }
    radio.setCRCLength(RF24_CRC_16);
    radio.setAutoAck(true);
    radio.setRetries(1, 12);
    radio.disableDynamicPayloads();
    radio.setPayloadSize(payloadSize);
    radio.flush_rx();
    radio.flush_tx();
    std::cerr << "radio RF24: канал " << channel << ", 2 Мбит/с\n";

    if (mode == "tx") transmit(radio);
    else receive(radio);
    radio.powerDown();
    return 0;
}
