/**
 * orxMCPBridge - a loadable orx plugin that exposes a running game to an MCP server.
 *
 * Load it in any orx game, without touching the game's code:
 *   - command line : mygame --plugin orxMCPBridge
 *   - config       : [Param] plugin = orxMCPBridge
 *   - at runtime   : Command.LoadPlugin orxMCPBridge   (from the orx console)
 *
 * It listens on a local TCP socket and runs every request on the main thread,
 * from the core clock, so it is safe to touch any orx module.
 *
 * Wire protocol (one request per line, one JSON response per line):
 *   PING                     -> engine version, working directory, frame, time
 *   AUTH <token>             -> required first when [MCPBridge] Token is set
 *   EVAL <command line>      -> orxCommand_Evaluate result + logs emitted during it
 *   COMMANDS [prefix]        -> registered commands and their prototypes
 *   SECTIONS [prefix]        -> config section names
 *   KEYS <section>           -> keys & values of a config section (with parent). Resolves values: runs
 *                               the commands they contain and draws random ones
 *   RAWKEYS <section>        -> same, but with literal values: nothing gets evaluated
 *   OBJECTS [name filter]    -> live objects: GUID, name, enabled, position, parent, group
 *   INPUTS                   -> inputs of the current input set: bindings, value, active, held
 *   INPUT <name> <value>     -> holds an input at this value, whatever the player does
 *   INPUT <name> reset       -> releases it. Also happens by itself when the client disconnects
 *   LOGS [since]             -> log lines with a sequence number greater than <since>
 *
 * Config ([MCPBridge] section, all optional):
 *   Port   = 4747            ; TCP port
 *   Host   = 127.0.0.1       ; bind address. Anything other than loopback exposes your game!
 *   Token  = secret          ; if set, clients must send "AUTH secret" first
 *   MaxRequestsPerFrame = 32
 *
 * License: zlib (same as orx).
 */

#include "orx.h"
#include "orxPluginAPI.h"

#ifdef __orxWINDOWS__
  #define _WINSOCK_DEPRECATED_NO_WARNINGS
  #include <winsock2.h>
  #include <ws2tcpip.h>
  #include <direct.h>
  typedef SOCKET                  mcpSOCKET;
  #define mcpINVALID_SOCKET       INVALID_SOCKET
  #define mcpCloseSocket          closesocket
  #define mcpWOULD_BLOCK()        (WSAGetLastError() == WSAEWOULDBLOCK)
  #define mcpGetCwd               _getcwd
  #pragma comment(lib, "ws2_32.lib")
#else
  #include <sys/socket.h>
  #include <netinet/in.h>
  #include <netinet/tcp.h>
  #include <arpa/inet.h>
  #include <fcntl.h>
  #include <unistd.h>
  #include <errno.h>
  typedef int                     mcpSOCKET;
  #define mcpINVALID_SOCKET       (-1)
  #define mcpCloseSocket          close
  #define mcpWOULD_BLOCK()        ((errno == EAGAIN) || (errno == EWOULDBLOCK))
  #define mcpGetCwd               getcwd
#endif

#include <stdio.h>
#include <stdarg.h>
#include <string.h>

/* Without this (or SO_NOSIGPIPE on macOS), sending to a client that's gone raises SIGPIPE, which kills the game */
#ifndef MSG_NOSIGNAL
  #define MSG_NOSIGNAL 0
#endif


/***************************************************************************
 * Defines                                                                 *
 ***************************************************************************/

#define mcpKZ_CONFIG_SECTION          "MCPBridge"
#define mcpKU32_DEFAULT_PORT          4747
#define mcpKZ_DEFAULT_HOST            "127.0.0.1"
#define mcpKU32_MAX_CLIENTS           4
#define mcpKU32_INPUT_BUFFER_SIZE     65536
#define mcpKU32_LOG_COUNT             1024
#define mcpKU32_LOG_LENGTH            1024
#define mcpKU32_RESULT_SIZE           16384
#define mcpKU32_DEFAULT_MAX_REQUESTS  32
#define mcpKU32_MAX_HELD_INPUTS       32


/***************************************************************************
 * Structures                                                              *
 ***************************************************************************/

typedef struct __mcpHELD_INPUT_t
{
  orxSTRINGID stSetID;   /* Values belong to a set, and the game can switch sets while we hold an input */
  orxSTRINGID stNameID;

} mcpHELD_INPUT;

typedef struct __mcpCLIENT_t
{
  mcpSOCKET stSocket;
  orxBOOL   bAuthenticated;
  mcpHELD_INPUT astHeld[mcpKU32_MAX_HELD_INPUTS];
  orxU32    u32HeldCount;
  orxU32    u32InputLength;
  orxCHAR   acInput[mcpKU32_INPUT_BUFFER_SIZE];

} mcpCLIENT;

typedef struct __mcpLOG_ENTRY_t
{
  orxU64        u64Sequence;
  orxDEBUG_LEVEL eLevel;
  orxCHAR       acText[mcpKU32_LOG_LENGTH];

} mcpLOG_ENTRY;

typedef struct __mcpBUFFER_t
{
  orxCHAR  *pcData;
  orxU32    u32Length;
  orxU32    u32Capacity;

} mcpBUFFER;

typedef struct __mcpSTATE_t
{
  orxBOOL               bReady;
  mcpSOCKET             stListener;
  mcpCLIENT            *apstClients[mcpKU32_MAX_CLIENTS];
  orxCHAR               acToken[256];
  orxU32                u32MaxRequestsPerFrame;
  orxU64                u64Frame;
  orxTHREAD_SEMAPHORE  *pstLogSemaphore;
  orxU64                u64LogSequence;
  mcpLOG_ENTRY         *astLogs;

} mcpSTATE;

static mcpSTATE sstMCP;


/***************************************************************************
 * Growable output buffer + JSON helpers                                   *
 ***************************************************************************/

static void mcpBuffer_Reserve(mcpBUFFER *_pstBuffer, orxU32 _u32Extra)
{
  if(_pstBuffer->u32Length + _u32Extra + 1 > _pstBuffer->u32Capacity)
  {
    orxU32 u32NewCapacity = orxMAX(_pstBuffer->u32Capacity * 2, _pstBuffer->u32Length + _u32Extra + 1024);
    _pstBuffer->pcData      = (orxCHAR *)orxMemory_Reallocate(_pstBuffer->pcData, u32NewCapacity, orxMEMORY_TYPE_TEMP);
    _pstBuffer->u32Capacity = u32NewCapacity;
  }
}

static void mcpBuffer_Append(mcpBUFFER *_pstBuffer, const orxCHAR *_zText, orxU32 _u32Length)
{
  mcpBuffer_Reserve(_pstBuffer, _u32Length);
  orxMemory_Copy(_pstBuffer->pcData + _pstBuffer->u32Length, _zText, _u32Length);
  _pstBuffer->u32Length += _u32Length;
  _pstBuffer->pcData[_pstBuffer->u32Length] = orxCHAR_NULL;
}

static void mcpBuffer_Raw(mcpBUFFER *_pstBuffer, const orxSTRING _zText)
{
  mcpBuffer_Append(_pstBuffer, _zText, orxString_GetLength(_zText));
}

static void mcpBuffer_Printf(mcpBUFFER *_pstBuffer, const orxSTRING _zFormat, ...)
{
  orxCHAR acTemp[512];
  va_list stArgs;
  int     iLength;

  va_start(stArgs, _zFormat);
  iLength = vsnprintf(acTemp, sizeof(acTemp), _zFormat, stArgs);
  va_end(stArgs);

  if(iLength > 0)
  {
    mcpBuffer_Append(_pstBuffer, acTemp, orxMIN((orxU32)iLength, (orxU32)sizeof(acTemp) - 1));
  }
}

/* Appends a JSON string literal (with quotes), escaping as needed */
static void mcpBuffer_String(mcpBUFFER *_pstBuffer, const orxSTRING _zText)
{
  const orxCHAR *pc;

  mcpBuffer_Append(_pstBuffer, "\"", 1);

  for(pc = (_zText != orxNULL) ? _zText : orxSTRING_EMPTY; *pc != orxCHAR_NULL; pc++)
  {
    orxCHAR c = *pc;

    switch(c)
    {
      case '"':  mcpBuffer_Append(_pstBuffer, "\\\"", 2); break;
      case '\\': mcpBuffer_Append(_pstBuffer, "\\\\", 2); break;
      case '\n': mcpBuffer_Append(_pstBuffer, "\\n", 2);  break;
      case '\r': mcpBuffer_Append(_pstBuffer, "\\r", 2);  break;
      case '\t': mcpBuffer_Append(_pstBuffer, "\\t", 2);  break;
      default:
      {
        if((unsigned char)c < 0x20)
        {
          mcpBuffer_Printf(_pstBuffer, "\\u%04x", (unsigned int)(unsigned char)c);
        }
        else
        {
          mcpBuffer_Append(_pstBuffer, &c, 1);
        }
        break;
      }
    }
  }

  mcpBuffer_Append(_pstBuffer, "\"", 1);
}

static void mcpBuffer_Key(mcpBUFFER *_pstBuffer, const orxSTRING _zKey)
{
  mcpBuffer_String(_pstBuffer, _zKey);
  mcpBuffer_Append(_pstBuffer, ":", 1);
}

static void mcpBuffer_Error(mcpBUFFER *_pstBuffer, const orxSTRING _zMessage)
{
  mcpBuffer_Raw(_pstBuffer, "{\"ok\":false,\"error\":");
  mcpBuffer_String(_pstBuffer, _zMessage);
  mcpBuffer_Raw(_pstBuffer, "}");
}

static orxBOOL mcpHasPrefix(const orxSTRING _zText, const orxSTRING _zPrefix)
{
  return ((_zPrefix == orxNULL) || (*_zPrefix == orxCHAR_NULL) || (orxString_NICompare(_zText, _zPrefix, orxString_GetLength(_zPrefix)) == 0)) ? orxTRUE : orxFALSE;
}


/***************************************************************************
 * Log capture                                                             *
 ***************************************************************************/

static orxSTATUS orxFASTCALL mcpLogCallback(orxDEBUG_LEVEL _eLevel, const orxSTRING _zFunction, const orxSTRING _zFile, orxU32 _u32Line, const orxSTRING _zLog)
{
  /* Logs can come from any thread */
  if((sstMCP.astLogs != orxNULL) && (sstMCP.pstLogSemaphore != orxNULL))
  {
    mcpLOG_ENTRY *pstEntry;
    orxU32        u32Length;

    orxThread_WaitSemaphore(sstMCP.pstLogSemaphore);

    sstMCP.u64LogSequence++;
    pstEntry              = &sstMCP.astLogs[sstMCP.u64LogSequence % mcpKU32_LOG_COUNT];
    pstEntry->u64Sequence = sstMCP.u64LogSequence;
    pstEntry->eLevel      = _eLevel;
    /* Copies text, dropping ANSI color sequences (ESC [ ... letter) */
    {
      const orxCHAR *pcSrc = (_zLog != orxNULL) ? _zLog : orxSTRING_EMPTY;
      orxCHAR       *pcDst = pstEntry->acText;
      orxCHAR       *pcEnd = pstEntry->acText + sizeof(pstEntry->acText) - 1;

      while((*pcSrc != orxCHAR_NULL) && (pcDst < pcEnd))
      {
        if((pcSrc[0] == 0x1B) && (pcSrc[1] == '['))
        {
          for(pcSrc += 2; (*pcSrc != orxCHAR_NULL) && !(((*pcSrc >= 'A') && (*pcSrc <= 'Z')) || ((*pcSrc >= 'a') && (*pcSrc <= 'z'))); pcSrc++);
          if(*pcSrc != orxCHAR_NULL) pcSrc++;
        }
        else
        {
          *pcDst++ = *pcSrc++;
        }
      }
      *pcDst = orxCHAR_NULL;
    }

    /* Trims trailing new lines */
    for(u32Length = orxString_GetLength(pstEntry->acText);
        (u32Length > 0) && ((pstEntry->acText[u32Length - 1] == '\n') || (pstEntry->acText[u32Length - 1] == '\r'));
        u32Length--)
    {
      pstEntry->acText[u32Length - 1] = orxCHAR_NULL;
    }

    orxThread_SignalSemaphore(sstMCP.pstLogSemaphore);
  }

  /* Never inhibits regular logging */
  return orxSTATUS_SUCCESS;
}

static orxU64 mcpLog_GetSequence()
{
  orxU64 u64Result;
  orxThread_WaitSemaphore(sstMCP.pstLogSemaphore);
  u64Result = sstMCP.u64LogSequence;
  orxThread_SignalSemaphore(sstMCP.pstLogSemaphore);
  return u64Result;
}

/* Appends "logs":[...] for all entries with sequence > _u64Since */
static void mcpLog_Write(mcpBUFFER *_pstBuffer, orxU64 _u64Since)
{
  orxU64 u64Seq, u64Last, u64First;
  orxBOOL bFirst = orxTRUE;

  orxThread_WaitSemaphore(sstMCP.pstLogSemaphore);

  u64Last  = sstMCP.u64LogSequence;
  u64First = (u64Last > mcpKU32_LOG_COUNT) ? u64Last - mcpKU32_LOG_COUNT + 1 : 1;
  u64First = orxMAX(u64First, _u64Since + 1);

  mcpBuffer_Raw(_pstBuffer, "\"logs\":[");
  for(u64Seq = u64First; u64Seq <= u64Last; u64Seq++)
  {
    const mcpLOG_ENTRY *pstEntry = &sstMCP.astLogs[u64Seq % mcpKU32_LOG_COUNT];
    if(!bFirst) mcpBuffer_Raw(_pstBuffer, ",");
    bFirst = orxFALSE;
    mcpBuffer_Printf(_pstBuffer, "{\"seq\":%llu,\"level\":%d,\"text\":", (unsigned long long)pstEntry->u64Sequence, (int)pstEntry->eLevel);
    mcpBuffer_String(_pstBuffer, pstEntry->acText);
    mcpBuffer_Raw(_pstBuffer, "}");
  }
  mcpBuffer_Printf(_pstBuffer, "],\"lastSeq\":%llu", (unsigned long long)u64Last);

  orxThread_SignalSemaphore(sstMCP.pstLogSemaphore);
}


/***************************************************************************
 * Request handlers                                                        *
 ***************************************************************************/

static void mcpHandle_Ping(mcpBUFFER *_pstOut)
{
  orxCHAR acCwd[1024] = {0};

  if(mcpGetCwd(acCwd, sizeof(acCwd) - 1) == orxNULL)
  {
    acCwd[0] = orxCHAR_NULL;
  }

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,\"bridge\":\"orxMCPBridge 1.0\",");
  mcpBuffer_Key(_pstOut, "version");
  mcpBuffer_String(_pstOut, orxSystem_GetVersionString()); /* running engine, not our headers */
  mcpBuffer_Raw(_pstOut, ",");
  mcpBuffer_Key(_pstOut, "cwd");
  mcpBuffer_String(_pstOut, acCwd);
  mcpBuffer_Printf(_pstOut, ",\"frame\":%llu,\"time\":%.4f,\"lastSeq\":%llu}",
                   (unsigned long long)sstMCP.u64Frame, orxSystem_GetTime(), (unsigned long long)mcpLog_GetSequence());
}

static void mcpHandle_Eval(const orxSTRING _zCommand, mcpBUFFER *_pstOut)
{
  orxCOMMAND_VAR  stResult;
  orxU64          u64Before;
  orxCHAR        *acResult;

  if((_zCommand == orxNULL) || (*_zCommand == orxCHAR_NULL))
  {
    mcpBuffer_Error(_pstOut, "EVAL needs a command line");
    return;
  }

  /* Unloading/reloading this very plugin from inside its own update would pull the code
   * out from under us (crash), so it's only allowed from the game or its console.
   * Covers Command.[Un]LoadPlugin and their built-in aliases Plugin.[Un]Load. */
  {
    orxSTRING zLower = orxString_LowerCase(orxString_Duplicate(_zCommand));
    orxBOOL   bSelf  = ((orxString_SearchString(zLower, "mcpbridge") != orxNULL)
                     && ((orxString_SearchString(zLower, "loadplugin") != orxNULL)
                      || (orxString_SearchString(zLower, "plugin.load") != orxNULL)
                      || (orxString_SearchString(zLower, "plugin.unload") != orxNULL))) ? orxTRUE : orxFALSE;
    orxString_Delete(zLower);
    if(bSelf != orxFALSE)
    {
      mcpBuffer_Error(_pstOut, "The bridge can't load/unload itself over its own connection; use the orx console or game code");
      return;
    }
  }

  acResult  = (orxCHAR *)orxMemory_Allocate(mcpKU32_RESULT_SIZE, orxMEMORY_TYPE_TEMP);
  u64Before = mcpLog_GetSequence();

  if(orxCommand_Evaluate(_zCommand, &stResult) != orxNULL)
  {
    acResult[0] = orxCHAR_NULL;
    orxCommand_PrintVar(acResult, mcpKU32_RESULT_SIZE, &stResult);
    mcpBuffer_Raw(_pstOut, "{\"ok\":true,");
    mcpBuffer_Key(_pstOut, "result");
    mcpBuffer_String(_pstOut, acResult);
  }
  else
  {
    mcpBuffer_Raw(_pstOut, "{\"ok\":false,");
    mcpBuffer_Key(_pstOut, "error");
    mcpBuffer_String(_pstOut, "Command failed or is unknown (see logs; try COMMANDS to list available ones)");
  }

  mcpBuffer_Raw(_pstOut, ",");
  mcpLog_Write(_pstOut, u64Before);
  mcpBuffer_Raw(_pstOut, "}");

  orxMemory_Free(acResult);
}

static void mcpHandle_Commands(const orxSTRING _zPrefix, mcpBUFFER *_pstOut)
{
  const orxSTRING zCommand;
  orxBOOL         bFirst = orxTRUE;

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,\"commands\":[");

  for(zCommand = orxCommand_GetNext(orxNULL, orxNULL, orxNULL);
      zCommand != orxNULL;
      zCommand = orxCommand_GetNext(orxNULL, zCommand, orxNULL))
  {
    if(mcpHasPrefix(zCommand, _zPrefix))
    {
      const orxSTRING zPrototype = orxCommand_GetPrototype(zCommand);
      if(!bFirst) mcpBuffer_Raw(_pstOut, ",");
      bFirst = orxFALSE;
      mcpBuffer_String(_pstOut, (zPrototype != orxNULL) ? zPrototype : zCommand);
    }
  }

  mcpBuffer_Raw(_pstOut, "]}");
}

static void mcpHandle_Sections(const orxSTRING _zPrefix, mcpBUFFER *_pstOut)
{
  orxU32  i, u32Count;
  orxBOOL bFirst = orxTRUE;

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,\"sections\":[");

  for(i = 0, u32Count = orxConfig_GetSectionCount(); i < u32Count; i++)
  {
    const orxSTRING zSection = orxConfig_GetSection(i);
    if((zSection != orxNULL) && mcpHasPrefix(zSection, _zPrefix))
    {
      if(!bFirst) mcpBuffer_Raw(_pstOut, ",");
      bFirst = orxFALSE;
      mcpBuffer_String(_pstOut, zSection);
    }
  }

  mcpBuffer_Raw(_pstOut, "]}");
}

/* Appends a config value as written: "text", or ["a","b"] for lists. Unlike the regular
 * getters, this never runs commands (%...) nor draws random values. */
static void mcpBuffer_RawValue(mcpBUFFER *_pstOut, const orxSTRING _zKey)
{
  orxSTRING zRaw = orxConfig_DuplicateRawValue(_zKey);

  /* Separators inside a block value ("a # b") don't make it a list */
  if((zRaw != orxNULL) && (strchr(zRaw, '#') != NULL) && (orxConfig_IsList(_zKey) != orxFALSE))
  {
    orxCHAR *pcItem, *pcNext;

    mcpBuffer_Raw(_pstOut, "[");
    for(pcItem = zRaw; pcItem != orxNULL; pcItem = pcNext)
    {
      if((pcNext = strchr(pcItem, '#')) != orxNULL)
      {
        *pcNext++ = orxCHAR_NULL;
      }
      mcpBuffer_String(_pstOut, pcItem);
      if(pcNext != orxNULL) mcpBuffer_Raw(_pstOut, ",");
    }
    mcpBuffer_Raw(_pstOut, "]");
  }
  else
  {
    mcpBuffer_String(_pstOut, zRaw);
  }

  if(zRaw != orxNULL)
  {
    orxString_Delete(zRaw);
  }
}

static void mcpHandle_Keys(const orxSTRING _zSection, orxBOOL _bRaw, mcpBUFFER *_pstOut)
{
  orxU32          i, u32Count;
  const orxSTRING zParent;

  if((_zSection == orxNULL) || (*_zSection == orxCHAR_NULL) || (orxConfig_HasSection(_zSection) == orxFALSE))
  {
    mcpBuffer_Error(_pstOut, "Unknown config section");
    return;
  }

  zParent = orxConfig_GetParent(_zSection);

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,");
  mcpBuffer_Key(_pstOut, "section");
  mcpBuffer_String(_pstOut, _zSection);
  mcpBuffer_Raw(_pstOut, ",");
  mcpBuffer_Key(_pstOut, "parent");
  if(zParent != orxNULL) mcpBuffer_String(_pstOut, zParent); else mcpBuffer_Raw(_pstOut, "null");
  mcpBuffer_Raw(_pstOut, ",\"keys\":{");

  orxConfig_PushSection(_zSection);

  for(i = 0, u32Count = orxConfig_GetKeyCount(); i < u32Count; i++)
  {
    const orxSTRING zKey = orxConfig_GetKey(i);

    if(i > 0) mcpBuffer_Raw(_pstOut, ",");
    mcpBuffer_Key(_pstOut, zKey);

    if(_bRaw != orxFALSE)
    {
      mcpBuffer_RawValue(_pstOut, zKey);
    }
    else if(orxConfig_IsList(zKey) != orxFALSE)
    {
      orxS32 j, s32Count = orxConfig_GetListCount(zKey);
      mcpBuffer_Raw(_pstOut, "[");
      for(j = 0; j < s32Count; j++)
      {
        if(j > 0) mcpBuffer_Raw(_pstOut, ",");
        mcpBuffer_String(_pstOut, orxConfig_GetListString(zKey, j));
      }
      mcpBuffer_Raw(_pstOut, "]");
    }
    else
    {
      mcpBuffer_String(_pstOut, orxConfig_GetString(zKey));
    }
  }

  orxConfig_PopSection();

  mcpBuffer_Raw(_pstOut, "}}");
}

static void mcpHandle_Objects(const orxSTRING _zFilter, mcpBUFFER *_pstOut)
{
  orxOBJECT  *pstObject;
  orxBOOL     bFirst = orxTRUE;
  orxU32      u32Count = 0;

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,\"objects\":[");

  for(pstObject = orxObject_GetNext(orxNULL, orxSTRINGID_UNDEFINED);
      pstObject != orxNULL;
      pstObject = orxObject_GetNext(pstObject, orxSTRINGID_UNDEFINED))
  {
    const orxSTRING zName = orxObject_GetName(pstObject);

    if((_zFilter == orxNULL) || (*_zFilter == orxCHAR_NULL) || (orxString_SearchString(zName, _zFilter) != orxNULL))
    {
      orxVECTOR     vPos;
      orxSTRUCTURE *pstParent = orxObject_GetParent(pstObject);
      orxSTRUCTURE *pstOwner  = orxObject_GetOwner(pstObject);

      orxObject_GetWorldPosition(pstObject, &vPos);

      if(!bFirst) mcpBuffer_Raw(_pstOut, ",");
      bFirst = orxFALSE;
      u32Count++;

      mcpBuffer_Printf(_pstOut, "{\"guid\":\"0x%016llX\",", (unsigned long long)orxStructure_GetGUID(pstObject));
      mcpBuffer_Key(_pstOut, "name");
      mcpBuffer_String(_pstOut, zName);
      mcpBuffer_Raw(_pstOut, ",");
      mcpBuffer_Key(_pstOut, "group");
      mcpBuffer_String(_pstOut, orxString_GetFromID(orxObject_GetGroupID(pstObject)));
      mcpBuffer_Printf(_pstOut, ",\"enabled\":%s,\"position\":[%g,%g,%g]",
                       orxObject_IsEnabled(pstObject) ? "true" : "false", vPos.fX, vPos.fY, vPos.fZ);
      if(pstParent != orxNULL)
        mcpBuffer_Printf(_pstOut, ",\"parent\":\"0x%016llX\"", (unsigned long long)orxStructure_GetGUID(pstParent));
      if(pstOwner != orxNULL)
        mcpBuffer_Printf(_pstOut, ",\"owner\":\"0x%016llX\"", (unsigned long long)orxStructure_GetGUID(pstOwner));
      mcpBuffer_Raw(_pstOut, "}");
    }
  }

  mcpBuffer_Printf(_pstOut, "],\"count\":%u}", u32Count);
}

static void mcpHandle_Logs(const orxSTRING _zSince, mcpBUFFER *_pstOut)
{
  orxU64 u64Since = 0;

  if((_zSince != orxNULL) && (*_zSince != orxCHAR_NULL))
  {
    orxString_ToU64(_zSince, &u64Since, orxNULL);
  }

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,");
  mcpLog_Write(_pstOut, u64Since);
  mcpBuffer_Raw(_pstOut, "}");
}

/* Finds an input held by a client, returns its index or orxU32_UNDEFINED */
static orxU32 mcpInput_FindHeld(const mcpCLIENT *_pstClient, orxSTRINGID _stSetID, orxSTRINGID _stNameID)
{
  orxU32 i;

  for(i = 0; i < _pstClient->u32HeldCount; i++)
  {
    if((_pstClient->astHeld[i].stSetID == _stSetID) && (_pstClient->astHeld[i].stNameID == _stNameID))
    {
      return i;
    }
  }
  return orxU32_UNDEFINED;
}

/* Gives a held input back to the player, in the set it was pressed in */
static void mcpInput_Release(mcpCLIENT *_pstClient, orxU32 _u32Index)
{
  const orxSTRING zSet     = orxString_GetFromID(_pstClient->astHeld[_u32Index].stSetID);
  const orxSTRING zName    = orxString_GetFromID(_pstClient->astHeld[_u32Index].stNameID);
  const orxSTRING zCurrent = orxInput_GetCurrentSet();

  if(orxString_Compare(zSet, zCurrent) == 0)
  {
    orxInput_ResetValue(zName);
  }
  else
  {
    const orxSTRING zIter;

    /* Selecting a set that was removed would create it again */
    for(zIter = orxInput_GetNextSet(orxNULL);
        (zIter != orxNULL) && (orxString_Compare(zIter, zSet) != 0);
        zIter = orxInput_GetNextSet(zIter));

    if(zIter != orxNULL)
    {
      orxInput_SelectSet(zSet);
      orxInput_ResetValue(zName);
      orxInput_SelectSet(zCurrent);
    }
  }

  _pstClient->astHeld[_u32Index] = _pstClient->astHeld[--_pstClient->u32HeldCount];
}

static void mcpHandle_Inputs(const mcpCLIENT *_pstClient, mcpBUFFER *_pstOut)
{
  const orxSTRING zSet = orxInput_GetCurrentSet();
  const orxSTRING zName;
  orxBOOL         bFirst = orxTRUE;

  mcpBuffer_Raw(_pstOut, "{\"ok\":true,");
  mcpBuffer_Key(_pstOut, "set");
  mcpBuffer_String(_pstOut, zSet);
  mcpBuffer_Raw(_pstOut, ",\"inputs\":[");

  for(zName = orxInput_GetNext(orxNULL); zName != orxNULL; zName = orxInput_GetNext(zName))
  {
    orxINPUT_TYPE aeTypes[orxINPUT_KU32_BINDING_NUMBER];
    orxENUM       aeIDs[orxINPUT_KU32_BINDING_NUMBER];
    orxINPUT_MODE aeModes[orxINPUT_KU32_BINDING_NUMBER];

    if(!bFirst) mcpBuffer_Raw(_pstOut, ",");
    bFirst = orxFALSE;

    mcpBuffer_Raw(_pstOut, "{");
    mcpBuffer_Key(_pstOut, "name");
    mcpBuffer_String(_pstOut, zName);
    mcpBuffer_Raw(_pstOut, ",\"bindings\":[");
    if(orxInput_GetBindingList(zName, aeTypes, aeIDs, aeModes) != orxSTATUS_FAILURE)
    {
      orxU32  i;
      orxBOOL bFirstBinding = orxTRUE;

      for(i = 0; i < orxINPUT_KU32_BINDING_NUMBER; i++)
      {
        if(aeTypes[i] != orxINPUT_TYPE_NONE)
        {
          if(!bFirstBinding) mcpBuffer_Raw(_pstOut, ",");
          bFirstBinding = orxFALSE;
          mcpBuffer_String(_pstOut, orxInput_GetBindingName(aeTypes[i], aeIDs[i], aeModes[i]));
        }
      }
    }
    mcpBuffer_Printf(_pstOut, "],\"value\":%g,\"active\":%s,\"held\":%s}", orxInput_GetValue(zName),
                     orxInput_IsActive(zName) ? "true" : "false",
                     (mcpInput_FindHeld(_pstClient, orxString_GetID(zSet), orxString_GetID(zName)) != orxU32_UNDEFINED) ? "true" : "false");
  }

  mcpBuffer_Raw(_pstOut, "]}");
}

/* _zArgs is modified in place */
static void mcpHandle_Input(mcpCLIENT *_pstClient, orxCHAR *_zArgs, mcpBUFFER *_pstOut)
{
  const orxSTRING zSet = orxInput_GetCurrentSet();
  const orxSTRING zName;
  orxCHAR        *zValue = strrchr(_zArgs, ' ');
  orxSTRINGID     stNameID;
  orxU32          i;

  if((zValue == orxNULL) || (zValue == _zArgs) || (zValue[1] == orxCHAR_NULL))
  {
    mcpBuffer_Error(_pstOut, "INPUT needs <name> <value|reset>");
    return;
  }
  *zValue++ = orxCHAR_NULL;

  if(orxString_ICompare(zValue, "reset") == 0)
  {
    orxBOOL bFound = orxFALSE;

    /* In whichever set(s) it was pressed */
    stNameID = orxString_GetID(_zArgs);
    for(i = _pstClient->u32HeldCount; i > 0; i--)
    {
      if(_pstClient->astHeld[i - 1].stNameID == stNameID)
      {
        mcpInput_Release(_pstClient, i - 1);
        bFound = orxTRUE;
      }
    }
    if(bFound == orxFALSE)
    {
      mcpBuffer_Error(_pstOut, "This connection doesn't hold that input (closing a connection releases its inputs)");
      return;
    }
  }
  else
  {
    orxFLOAT        fValue;
    const orxSTRING zRemaining = orxSTRING_EMPTY;

    /* The range check also refuses NaN */
    if((orxString_ToFloat(zValue, &fValue, &zRemaining) == orxSTATUS_FAILURE) || (*zRemaining != orxCHAR_NULL)
    || !((fValue >= -1000000.0f) && (fValue <= 1000000.0f)))
    {
      mcpBuffer_Error(_pstOut, "Input value must be a number, or reset");
      return;
    }

    /* Setting an unknown input would create it */
    for(zName = orxInput_GetNext(orxNULL);
        (zName != orxNULL) && (orxString_Compare(zName, _zArgs) != 0);
        zName = orxInput_GetNext(zName));
    if(zName == orxNULL)
    {
      mcpBuffer_Error(_pstOut, "No such input in the current input set (names are case-sensitive, see INPUTS)");
      return;
    }
    stNameID = orxString_GetID(zName);

    for(i = 0; i < mcpKU32_MAX_CLIENTS; i++)
    {
      if((sstMCP.apstClients[i] != orxNULL) && (sstMCP.apstClients[i] != _pstClient)
      && (mcpInput_FindHeld(sstMCP.apstClients[i], orxString_GetID(zSet), stNameID) != orxU32_UNDEFINED))
      {
        mcpBuffer_Error(_pstOut, "Another connection already holds that input");
        return;
      }
    }

    if(mcpInput_FindHeld(_pstClient, orxString_GetID(zSet), stNameID) == orxU32_UNDEFINED)
    {
      if(_pstClient->u32HeldCount >= mcpKU32_MAX_HELD_INPUTS)
      {
        mcpBuffer_Error(_pstOut, "Too many held inputs");
        return;
      }
      _pstClient->astHeld[_pstClient->u32HeldCount].stSetID  = orxString_GetID(zSet);
      _pstClient->astHeld[_pstClient->u32HeldCount].stNameID = stNameID;
      _pstClient->u32HeldCount++;
    }
    orxInput_SetPermanentValue(zName, fValue);
  }

  mcpBuffer_Raw(_pstOut, "{\"ok\":true}");
}

/* Dispatches one request line. _zLine is modified in place. */
static void mcpHandleRequest(mcpCLIENT *_pstClient, orxCHAR *_zLine, mcpBUFFER *_pstOut)
{
  orxCHAR *zVerb = _zLine, *zArgs;

  /* Splits verb / args */
  for(zArgs = zVerb; (*zArgs != orxCHAR_NULL) && (*zArgs != ' '); zArgs++);
  if(*zArgs == ' ')
  {
    *zArgs++ = orxCHAR_NULL;
    while(*zArgs == ' ') zArgs++;
  }

  if(orxString_ICompare(zVerb, "AUTH") == 0)
  {
    if((sstMCP.acToken[0] == orxCHAR_NULL) || (orxString_Compare(zArgs, sstMCP.acToken) == 0))
    {
      _pstClient->bAuthenticated = orxTRUE;
      mcpBuffer_Raw(_pstOut, "{\"ok\":true}");
    }
    else
    {
      mcpBuffer_Error(_pstOut, "Invalid token");
    }
  }
  else if(_pstClient->bAuthenticated == orxFALSE)
  {
    mcpBuffer_Error(_pstOut, "Not authenticated: send AUTH <token> first");
  }
  else if(orxString_ICompare(zVerb, "PING") == 0)     mcpHandle_Ping(_pstOut);
  else if(orxString_ICompare(zVerb, "EVAL") == 0)     mcpHandle_Eval(zArgs, _pstOut);
  else if(orxString_ICompare(zVerb, "COMMANDS") == 0) mcpHandle_Commands(zArgs, _pstOut);
  else if(orxString_ICompare(zVerb, "SECTIONS") == 0) mcpHandle_Sections(zArgs, _pstOut);
  else if(orxString_ICompare(zVerb, "KEYS") == 0)     mcpHandle_Keys(zArgs, orxFALSE, _pstOut);
  else if(orxString_ICompare(zVerb, "RAWKEYS") == 0)  mcpHandle_Keys(zArgs, orxTRUE, _pstOut);
  else if(orxString_ICompare(zVerb, "OBJECTS") == 0)  mcpHandle_Objects(zArgs, _pstOut);
  else if(orxString_ICompare(zVerb, "INPUTS") == 0)   mcpHandle_Inputs(_pstClient, _pstOut);
  else if(orxString_ICompare(zVerb, "INPUT") == 0)    mcpHandle_Input(_pstClient, zArgs, _pstOut);
  else if(orxString_ICompare(zVerb, "LOGS") == 0)     mcpHandle_Logs(zArgs, _pstOut);
  else                                                mcpBuffer_Error(_pstOut, "Unknown verb (PING, EVAL, COMMANDS, SECTIONS, KEYS, RAWKEYS, OBJECTS, INPUTS, INPUT, LOGS)");

  mcpBuffer_Raw(_pstOut, "\n");
}


/***************************************************************************
 * Networking                                                              *
 ***************************************************************************/

static void mcpSetNonBlocking(mcpSOCKET _stSocket)
{
#ifdef __orxWINDOWS__
  u_long ulMode = 1;
  ioctlsocket(_stSocket, FIONBIO, &ulMode);
#else
  fcntl(_stSocket, F_SETFL, fcntl(_stSocket, F_GETFL, 0) | O_NONBLOCK);
#endif
}

static void mcpCloseClient(orxU32 _u32Index)
{
  mcpCLIENT *pstClient = sstMCP.apstClients[_u32Index];
  if(pstClient != orxNULL)
  {
    /* orx may already be shutting down */
    while((pstClient->u32HeldCount > 0) && (orxModule_IsInitialized(orxMODULE_ID_INPUT) != orxFALSE))
    {
      mcpInput_Release(pstClient, pstClient->u32HeldCount - 1);
    }
    mcpCloseSocket(pstClient->stSocket);
    orxMemory_Free(pstClient);
    sstMCP.apstClients[_u32Index] = orxNULL;
  }
}

static orxBOOL mcpSendAll(mcpSOCKET _stSocket, const orxCHAR *_pcData, orxU32 _u32Length)
{
  orxU32 u32Sent = 0;
  orxU32 u32Retries = 0;

  while(u32Sent < _u32Length)
  {
    int iResult = (int)send(_stSocket, _pcData + u32Sent, (int)(_u32Length - u32Sent), MSG_NOSIGNAL);
    if(iResult > 0)
    {
      u32Sent += (orxU32)iResult;
      u32Retries = 0;
    }
    else if((iResult < 0) && mcpWOULD_BLOCK() && (u32Retries++ < 2000))
    {
      /* Local client is slow to read: wait a bit (max ~2s) */
      orxSystem_Delay(orxFLOAT_1 / 1000.0f);
    }
    else
    {
      return orxFALSE;
    }
  }
  return orxTRUE;
}

static void mcpAccept()
{
  mcpSOCKET stSocket;

  while((stSocket = accept(sstMCP.stListener, orxNULL, orxNULL)) != mcpINVALID_SOCKET)
  {
    orxU32 i;

#ifdef SO_NOSIGPIPE
    {
      int iNoSigPipe = 1;
      setsockopt(stSocket, SOL_SOCKET, SO_NOSIGPIPE, (const char *)&iNoSigPipe, sizeof(iNoSigPipe));
    }
#endif

    for(i = 0; (i < mcpKU32_MAX_CLIENTS) && (sstMCP.apstClients[i] != orxNULL); i++);

    if(i < mcpKU32_MAX_CLIENTS)
    {
      mcpCLIENT *pstClient = (mcpCLIENT *)orxMemory_Allocate(sizeof(mcpCLIENT), orxMEMORY_TYPE_MAIN);
      int iFlag = 1;

      orxMemory_Zero(pstClient, sizeof(mcpCLIENT));
      pstClient->stSocket       = stSocket;
      pstClient->bAuthenticated = (sstMCP.acToken[0] == orxCHAR_NULL) ? orxTRUE : orxFALSE;
      mcpSetNonBlocking(stSocket);
      setsockopt(stSocket, IPPROTO_TCP, TCP_NODELAY, (const char *)&iFlag, sizeof(iFlag));
      sstMCP.apstClients[i] = pstClient;
      orxLOG("[MCPBridge] Client connected (slot %u)", i);
    }
    else
    {
      static const char szBusy[] = "{\"ok\":false,\"error\":\"Too many clients\"}\n";
      send(stSocket, szBusy, (int)sizeof(szBusy) - 1, MSG_NOSIGNAL);
      mcpCloseSocket(stSocket);
    }
  }
}

static void orxFASTCALL mcpUpdate(const orxCLOCK_INFO *_pstClockInfo, void *_pContext)
{
  orxU32    i, u32Handled = 0;
  mcpBUFFER stOut = {0};

  sstMCP.u64Frame++;

  mcpAccept();

  for(i = 0; i < mcpKU32_MAX_CLIENTS; i++)
  {
    mcpCLIENT *pstClient = sstMCP.apstClients[i];
    orxBOOL    bClose = orxFALSE;

    if(pstClient == orxNULL)
    {
      continue;
    }

    /* Reads what's available */
    for(;;)
    {
      orxU32 u32Free = mcpKU32_INPUT_BUFFER_SIZE - 1 - pstClient->u32InputLength;
      int    iRead;

      if(u32Free == 0)
      {
        static const char szTooLong[] = "{\"ok\":false,\"error\":\"Request line too long\"}\n";
        mcpSendAll(pstClient->stSocket, szTooLong, sizeof(szTooLong) - 1);
        bClose = orxTRUE;
        break;
      }

      iRead = (int)recv(pstClient->stSocket, pstClient->acInput + pstClient->u32InputLength, (int)u32Free, 0);
      if(iRead > 0)
      {
        pstClient->u32InputLength += (orxU32)iRead;
      }
      else
      {
        if((iRead == 0) || !mcpWOULD_BLOCK())
        {
          bClose = orxTRUE;
        }
        break;
      }
    }

    /* Handles complete lines */
    while(!bClose && (u32Handled < sstMCP.u32MaxRequestsPerFrame))
    {
      orxCHAR *pcEnd;
      orxU32   u32LineLength;

      pstClient->acInput[pstClient->u32InputLength] = orxCHAR_NULL;
      pcEnd = (orxCHAR *)memchr(pstClient->acInput, '\n', pstClient->u32InputLength);
      if(pcEnd == orxNULL)
      {
        break;
      }

      *pcEnd        = orxCHAR_NULL;
      u32LineLength = (orxU32)(pcEnd - pstClient->acInput);
      if((u32LineLength > 0) && (pstClient->acInput[u32LineLength - 1] == '\r'))
      {
        pstClient->acInput[u32LineLength - 1] = orxCHAR_NULL;
      }

      if(pstClient->acInput[0] != orxCHAR_NULL)
      {
        stOut.u32Length = 0;
        mcpHandleRequest(pstClient, pstClient->acInput, &stOut);
        u32Handled++;
        if(!mcpSendAll(pstClient->stSocket, stOut.pcData, stOut.u32Length))
        {
          bClose = orxTRUE;
        }
      }

      /* Shifts remaining input */
      pstClient->u32InputLength -= u32LineLength + 1;
      orxMemory_Move(pstClient->acInput, pcEnd + 1, pstClient->u32InputLength);
    }

    if(bClose)
    {
      orxLOG("[MCPBridge] Client disconnected (slot %u)", i);
      mcpCloseClient(i);
    }
  }

  if(stOut.pcData != orxNULL)
  {
    orxMemory_Free(stOut.pcData);
  }
}


/***************************************************************************
 * Init / Exit                                                             *
 ***************************************************************************/

static orxSTATUS mcpInit()
{
  orxU32              u32Port = mcpKU32_DEFAULT_PORT;
  orxCHAR             acHost[64];
  struct sockaddr_in  stAddress;
  int                 iReuse = 1;

  orxMemory_Zero(&sstMCP, sizeof(sstMCP));
  sstMCP.stListener             = mcpINVALID_SOCKET;
  sstMCP.u32MaxRequestsPerFrame = mcpKU32_DEFAULT_MAX_REQUESTS;
  orxString_NPrint(acHost, sizeof(acHost), "%s", mcpKZ_DEFAULT_HOST);

  /* Reads config */
  orxConfig_PushSection(mcpKZ_CONFIG_SECTION);
  if(orxConfig_HasValue("Port"))                u32Port = orxConfig_GetU32("Port");
  if(orxConfig_HasValue("Host"))                orxString_NPrint(acHost, sizeof(acHost), "%s", orxConfig_GetString("Host"));
  if(orxConfig_HasValue("Token"))               orxString_NPrint(sstMCP.acToken, sizeof(sstMCP.acToken), "%s", orxConfig_GetString("Token"));
  if(orxConfig_HasValue("MaxRequestsPerFrame")) sstMCP.u32MaxRequestsPerFrame = orxMAX(1, orxConfig_GetU32("MaxRequestsPerFrame"));
  orxConfig_PopSection();

#ifdef __orxWINDOWS__
  {
    WSADATA stData;
    WSAStartup(MAKEWORD(2, 2), &stData);
  }
#endif

  /* Opens listener */
  sstMCP.stListener = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
  if(sstMCP.stListener == mcpINVALID_SOCKET)
  {
    orxLOG("[MCPBridge] Can't create socket");
    return orxSTATUS_FAILURE;
  }
  setsockopt(sstMCP.stListener, SOL_SOCKET, SO_REUSEADDR, (const char *)&iReuse, sizeof(iReuse));

  orxMemory_Zero(&stAddress, sizeof(stAddress));
  stAddress.sin_family      = AF_INET;
  stAddress.sin_port        = htons((unsigned short)u32Port);
  stAddress.sin_addr.s_addr = inet_addr(acHost);

  if((bind(sstMCP.stListener, (struct sockaddr *)&stAddress, sizeof(stAddress)) != 0)
  || (listen(sstMCP.stListener, 4) != 0))
  {
    orxLOG("[MCPBridge] Can't listen on %s:%u (port in use?)", acHost, u32Port);
    mcpCloseSocket(sstMCP.stListener);
    sstMCP.stListener = mcpINVALID_SOCKET;
    return orxSTATUS_FAILURE;
  }
  mcpSetNonBlocking(sstMCP.stListener);

  /* Log capture */
  sstMCP.astLogs          = (mcpLOG_ENTRY *)orxMemory_Allocate(sizeof(mcpLOG_ENTRY) * mcpKU32_LOG_COUNT, orxMEMORY_TYPE_MAIN);
  orxMemory_Zero(sstMCP.astLogs, sizeof(mcpLOG_ENTRY) * mcpKU32_LOG_COUNT);
  sstMCP.pstLogSemaphore  = orxThread_CreateSemaphore(1);
  orxDEBUG_SET_LOG_CALLBACK(mcpLogCallback);

  /* Polls on the core clock, after the game's own updates */
  if(orxClock_Register(orxClock_Get(orxCLOCK_KZ_CORE), mcpUpdate, orxNULL, orxMODULE_ID_MAIN, orxCLOCK_PRIORITY_LOWEST) == orxSTATUS_FAILURE)
  {
    orxLOG("[MCPBridge] Can't register on core clock");
    return orxSTATUS_FAILURE;
  }

  sstMCP.bReady = orxTRUE;

  if(orxString_Compare(acHost, "127.0.0.1") != 0)
  {
    orxLOG("[MCPBridge] WARNING: listening on %s, not loopback. Anyone who can reach this port can run commands in your game.", acHost);
  }
  orxLOG("[MCPBridge] Listening on %s:%u%s", acHost, u32Port, (sstMCP.acToken[0] != orxCHAR_NULL) ? " (token required)" : "");

  return orxSTATUS_SUCCESS;
}

static void mcpExit()
{
  orxU32 i;

  if(sstMCP.bReady == orxFALSE)
  {
    return;
  }

  orxClock_Unregister(orxClock_Get(orxCLOCK_KZ_CORE), mcpUpdate, orxNULL);
  orxDEBUG_SET_LOG_CALLBACK(orxNULL);

  for(i = 0; i < mcpKU32_MAX_CLIENTS; i++)
  {
    mcpCloseClient(i);
  }
  if(sstMCP.stListener != mcpINVALID_SOCKET)
  {
    mcpCloseSocket(sstMCP.stListener);
  }

  if(sstMCP.pstLogSemaphore != orxNULL)
  {
    orxThread_DeleteSemaphore(sstMCP.pstLogSemaphore);
  }
  if(sstMCP.astLogs != orxNULL)
  {
    orxMemory_Free(sstMCP.astLogs);
  }

#ifdef __orxWINDOWS__
  WSACleanup();
#endif

  orxMemory_Zero(&sstMCP, sizeof(sstMCP));
  sstMCP.stListener = mcpINVALID_SOCKET;
}

static orxSTATUS orxFASTCALL mcpEntryPoint(orxPLUGIN_ENTRY_MODE _eMode)
{
  switch(_eMode)
  {
    case orxPLUGIN_ENTRY_MODE_INIT:
    case orxPLUGIN_ENTRY_MODE_SWAP_IN:
      return mcpInit();

    case orxPLUGIN_ENTRY_MODE_EXIT:
    case orxPLUGIN_ENTRY_MODE_SWAP_OUT:
      mcpExit();
      return orxSTATUS_SUCCESS;

    default:
      return orxSTATUS_SUCCESS;
  }
}

orxPLUGIN_DECLARE_ENTRY_POINT(mcpEntryPoint);
