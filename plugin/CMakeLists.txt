# Builds the orxMCPBridge plugin for the three orx build flavours:
#   orxMCPBridged  (debug,   for games linked with orxd)
#   orxMCPBridgep  (profile, for games linked with orxp)
#   orxMCPBridge   (release, for games linked with orx)
#
# Needs the orx sources/SDK. Point ORX_ROOT at orx's "code" folder; orx's setup script
# already exports it as the ORX environment variable.
#
#   cmake -B build -DORX_ROOT=$ORX && cmake --build build --config Release
#
# Copy the resulting library next to your game's executable (its bin folder).

cmake_minimum_required(VERSION 3.16)
project(orxMCPBridge C)

if(NOT ORX_ROOT)
  set(ORX_ROOT "$ENV{ORX}")
endif()
if(NOT EXISTS "${ORX_ROOT}/include/orx.h")
  message(FATAL_ERROR "Set ORX_ROOT (or the ORX env var) to orx's 'code' folder (the one containing include/orx.h)")
endif()

set(FLAVOURS d p "")
set(FLAVOUR_DEFINES_d __orxDEBUG__)
set(FLAVOUR_DEFINES_p __orxPROFILER__)
set(FLAVOUR_DEFINES_  "")

set(BUILT_ANY FALSE)
foreach(SUFFIX IN LISTS FLAVOURS)
  # Only build flavours whose orx library has been built
  file(GLOB ORX_LIB "${ORX_ROOT}/lib/dynamic/*orx${SUFFIX}.so" "${ORX_ROOT}/lib/dynamic/*orx${SUFFIX}.dylib" "${ORX_ROOT}/lib/dynamic/orx${SUFFIX}.lib")
  if(NOT ORX_LIB)
    message(STATUS "Skipping orxMCPBridge${SUFFIX}: orx${SUFFIX} library not found in ${ORX_ROOT}/lib/dynamic")
    continue()
  endif()
  set(BUILT_ANY TRUE)
  set(TARGET orxMCPBridge${SUFFIX})
  add_library(${TARGET} MODULE orxMCPBridge.c)
  set_target_properties(${TARGET} PROPERTIES PREFIX "" OUTPUT_NAME ${TARGET})
  target_include_directories(${TARGET} PRIVATE "${ORX_ROOT}/include")
  if(FLAVOUR_DEFINES_${SUFFIX})
    target_compile_definitions(${TARGET} PRIVATE ${FLAVOUR_DEFINES_${SUFFIX}})
  endif()

  # Link against the matching orx library (orxd / orxp / orx). At runtime the game has
  # already loaded it, so the plugin simply shares that copy.
  target_link_directories(${TARGET} PRIVATE "${ORX_ROOT}/lib/dynamic")
  target_link_libraries(${TARGET} PRIVATE orx${SUFFIX})
  if(WIN32)
    target_link_libraries(${TARGET} PRIVATE ws2_32)
  else()
    target_compile_options(${TARGET} PRIVATE -fPIC -Wall -Wno-unused-function)
  endif()
endforeach()

if(NOT BUILT_ANY)
  message(FATAL_ERROR "No orx library found in ${ORX_ROOT}/lib/dynamic: build orx first")
endif()
