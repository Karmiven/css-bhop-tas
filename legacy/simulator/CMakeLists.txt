cmake_minimum_required(VERSION 3.20)
project(bhop_simulator CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_library(movement STATIC
    src/movement.cpp
)
target_include_directories(movement PUBLIC include)

add_executable(sim_cli
    src/main.cpp
)
target_link_libraries(sim_cli PRIVATE movement)

# TODO: add pybind11 target once Python bindings are needed
# (optimizer/ can shell out to sim_cli via subprocess until then)
