cmake_minimum_required(VERSION 3.20)
project(market_replay LANGUAGES CXX)

find_package(ZLIB REQUIRED)
find_package(Python3 3.10 REQUIRED COMPONENTS Interpreter)
option(REPLAY_SANITIZERS "Enable address and undefined behavior checks" OFF)

add_library(replay src/itch.cpp src/book.cpp)
target_include_directories(replay PUBLIC src)
target_compile_features(replay PUBLIC cxx_std_20)
target_link_libraries(replay PUBLIC ZLIB::ZLIB)
target_compile_options(replay PRIVATE -Wall -Wextra -Wpedantic)
if(REPLAY_SANITIZERS)
    target_compile_options(replay PUBLIC -fsanitize=address,undefined -fno-omit-frame-pointer)
    target_link_options(replay PUBLIC -fsanitize=address,undefined)
endif()

add_executable(replay-core src/main.cpp)
target_link_libraries(replay-core PRIVATE replay)
configure_file(src/market-replay.in market-replay @ONLY)
enable_testing()
add_test(NAME pipeline COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/pipeline.py
    ${CMAKE_CURRENT_BINARY_DIR}/market-replay)
