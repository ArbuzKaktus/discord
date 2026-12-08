cmake_minimum_required(VERSION 3.20)
project(phys_radio LANGUAGES CXX)

find_path(RF24_INCLUDE_DIR NAMES RF24/RF24.h PATHS /opt/rf24/include REQUIRED)
find_library(RF24_LIBRARY NAMES rf24 PATHS /opt/rf24/lib REQUIRED)
find_package(Threads REQUIRED)

add_executable(gettingstarted /opt/rf24-src/examples_linux/gettingstarted.cpp)
add_executable(radio-link src/radio_link.cpp)
foreach(target IN ITEMS gettingstarted radio-link)
    target_compile_features(${target} PRIVATE cxx_std_17)
    target_include_directories(${target} PRIVATE "${RF24_INCLUDE_DIR}")
    target_link_libraries(${target} PRIVATE "${RF24_LIBRARY}" Threads::Threads)
    set_target_properties(${target} PROPERTIES INSTALL_RPATH "$ORIGIN")
endforeach()

install(TARGETS gettingstarted radio-link RUNTIME DESTINATION .)
file(REAL_PATH /opt/rf24/lib/librf24.so.1 RF24_RUNTIME_LIBRARY)
install(FILES "${RF24_RUNTIME_LIBRARY}" DESTINATION . RENAME librf24.so.1)
