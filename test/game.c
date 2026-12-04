#include "orx.h"
static orxSTATUS orxFASTCALL Init()
{
  orxViewport_CreateFromConfig("Viewport");
  orxObject_CreateFromConfig("Scene");
  return orxSTATUS_SUCCESS;
}
static orxSTATUS orxFASTCALL Run() { return orxSTATUS_SUCCESS; }
static void orxFASTCALL Exit() {}
int main(int argc, char **argv) { orx_Execute(argc, argv, Init, Run, Exit); return 0; }
