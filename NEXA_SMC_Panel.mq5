//+------------------------------------------------------------------+
//| NEXA_SMC_Panel.mq5                                               |
//| Score-based SMC signal dashboard with locked TP1-TP3 plan.       |
//| FORWARD-TEST TOOL: it draws a panel and levels, it NEVER trades. |
//+------------------------------------------------------------------+
#property copyright "Kris"
#property version   "1.00"
#property description "SMC-style score panel (trend stack + BOS + ADX/RSI/volume/session)."
#property description "Tracks a locked plan (Entry, SL, TP1-TP3) and logs results to CSV. Places no orders."
#property indicator_chart_window
#property indicator_buffers 0
#property indicator_plots   0

//--- inputs
input group "=== Trend bias (EMA stack on 3 timeframes) ==="
input ENUM_TIMEFRAMES InpTFHigh = PERIOD_H1;   // Higher timeframe
input ENUM_TIMEFRAMES InpTFLow  = PERIOD_M5;   // Lower timeframe (chart TF is the middle one)
input int    InpEmaFast = 5;
input int    InpEmaMid  = 9;
input int    InpEmaSlow = 34;

input group "=== Structure (swing break of structure) ==="
input int    InpSwingLen  = 5;      // Bars each side to confirm a swing
input int    InpSwingScan = 200;    // How far back to look for swings

input group "=== Momentum filters ==="
input int    InpADXPeriod = 14;
input double InpADXMin    = 20.0;   // ADX needed to score trend strength
input int    InpRSIPeriod = 14;
input double InpRSIOB     = 75.0;   // Overbought: no buy points above this
input double InpRSIOS     = 25.0;   // Oversold: no sell points below this
input int    InpATRPeriod = 14;
input double InpVolMult   = 1.2;    // Tick volume vs 20-bar average

input group "=== Session (GMT hours, 24h) ==="
input int    InpLonStart = 7;
input int    InpLonEnd   = 16;
input int    InpNYStart  = 12;
input int    InpNYEnd    = 21;

input group "=== Signal rules ==="
input int    InpMinScore     = 65;    // Winning side must reach this score
input int    InpMinGap       = 20;    // ...and lead the other side by this much
input double InpMaxSpread    = 0.80;  // Max spread in PRICE units (XAUUSD: 0.80 = 80 cents)
input int    InpCooldownBars = 4;     // Bars to wait after a plan closes

input group "=== Locked trade plan ==="
input double InpSLATR = 1.5;          // SL distance = ATR x this
input double InpRR1   = 1.0;          // TP1 in R
input double InpRR2   = 2.0;          // TP2 in R
input double InpRR3   = 3.0;          // TP3 in R
input bool   InpBE    = true;         // After TP1, stop moves to entry

input group "=== Alerts / log / layout ==="
input bool   InpAlert    = true;
input bool   InpPush     = false;     // Needs MetaQuotes ID set in MT5 options
input bool   InpLog      = true;
input string InpLogFile  = "NEXA_SMC_log.csv";   // Saved in MQL5\Files
input int    InpPanelX   = 10;
input int    InpPanelY   = 25;

//--- evaluation result
struct SEval
{
   int    bull, bear;
   int    tr[3];
   double adx, pdi, mdi, rsi, atr, volx;
   int    bos;          // +1 bull, -1 bear, 0 none
   int    pd;           // +1 discount, -1 premium, 0 n/a
   bool   sessActive;
   string sess;
};

//--- handles
int hF[3], hM[3], hS[3];
ENUM_TIMEFRAMES g_tf[3];
int hADX=INVALID_HANDLE, hRSI=INVALID_HANDLE, hATR=INVALID_HANDLE;

//--- state
SEval    g_e;
bool     g_ready=false, g_first=true;
int      g_sig=0;
double   g_spread=0.0;
datetime g_lastBar=0;
int      g_cool=999;

int      g_dir=0;                 // active plan direction (0 = none)
double   g_entry=0, g_sl=0, g_tp[3];
bool     g_hit[3];
datetime g_planTime=0;
int      g_nPlans=0, g_nTP3=0, g_nBE=0, g_nSL=0;

//+------------------------------------------------------------------+
string PeriodStr(ENUM_TIMEFRAMES tf){ return StringSubstr(EnumToString(tf),7); }

string BarStr(int v)
{
   int n=MathMax(0,MathMin(10,v/10));
   string s="";
   for(int i=0;i<10;i++) s+=(i<n)?"#":"-";
   return s;
}

string DirStr(int d){ return (d>0)?"BULL":((d<0)?"BEAR":"FLAT"); }

bool Get1(int h,int buf,double &v)
{
   double b[1];
   if(CopyBuffer(h,buf,1,1,b)!=1) return false;
   v=b[0];
   return true;
}

bool TrendDir(int k,int &d)
{
   double f,m,s;
   if(!Get1(hF[k],0,f)||!Get1(hM[k],0,m)||!Get1(hS[k],0,s)) return false;
   d=0;
   if(f>m && m>s) d=1;
   else if(f<m && m<s) d=-1;
   return true;
}

string SessionName(bool &active)
{
   MqlDateTime dt;
   TimeToStruct(TimeGMT(),dt);
   int h=dt.hour;
   bool lon=(h>=InpLonStart && h<InpLonEnd);
   bool ny =(h>=InpNYStart  && h<InpNYEnd);
   active=(lon||ny);
   if(lon&&ny) return "LONDON/NY OVERLAP";
   if(lon)     return "LONDON";
   if(ny)      return "NEW YORK";
   return "ASIA / OFF-HOURS";
}

//+------------------------------------------------------------------+
//| Score the last CLOSED bar                                        |
//+------------------------------------------------------------------+
bool Evaluate(SEval &e)
{
   e.bull=0; e.bear=0; e.bos=0; e.pd=0;

   // 1) Trend stack on 3 timeframes (10 pts each = 30)
   for(int k=0;k<3;k++)
   {
      int d;
      if(!TrendDir(k,d)) return false;
      e.tr[k]=d;
      if(d>0) e.bull+=10; else if(d<0) e.bear+=10;
   }

   // 2) Structure (BOS 25, or premium/discount 10 when no BOS)
   int L=InpSwingLen;
   int need=InpSwingScan+2*L+25;
   MqlRates r[];
   ArraySetAsSeries(r,true);
   if(CopyRates(_Symbol,_Period,0,need,r)<need) return false;

   double swH=0, swL=0;
   bool fH=false, fL=false;
   for(int i=L+1; i<=need-L-1 && !(fH&&fL); i++)
   {
      if(!fH)
      {
         bool ok=true;
         for(int j=1;j<=L;j++)
            if(r[i].high<=r[i-j].high || r[i].high<r[i+j].high){ ok=false; break; }
         if(ok){ swH=r[i].high; fH=true; }
      }
      if(!fL)
      {
         bool ok=true;
         for(int j=1;j<=L;j++)
            if(r[i].low>=r[i-j].low || r[i].low>r[i+j].low){ ok=false; break; }
         if(ok){ swL=r[i].low; fL=true; }
      }
   }
   double c1=r[1].close;
   if(fH && c1>swH){ e.bos=1;  e.bull+=25; }
   else if(fL && c1<swL){ e.bos=-1; e.bear+=25; }
   else if(fH && fL && swH>swL)
   {
      double mid=(swH+swL)/2.0;
      if(c1<mid){ e.pd=1;  e.bull+=10; }   // discount favours buys
      else      { e.pd=-1; e.bear+=10; }   // premium favours sells
   }

   // 3) ADX strength (15)
   if(!Get1(hADX,0,e.adx)||!Get1(hADX,1,e.pdi)||!Get1(hADX,2,e.mdi)) return false;
   if(e.adx>=InpADXMin)
   {
      if(e.pdi>e.mdi) e.bull+=15; else e.bear+=15;
   }

   // 4) RSI (10)
   if(!Get1(hRSI,0,e.rsi)) return false;
   if(e.rsi>=55.0 && e.rsi<=InpRSIOB) e.bull+=10;
   else if(e.rsi<=45.0 && e.rsi>=InpRSIOS) e.bear+=10;

   // 5) Volume momentum (10)
   double sum=0;
   for(int i=2;i<=21;i++) sum+=(double)r[i].tick_volume;
   double avg=sum/20.0;
   e.volx=(avg>0)?(double)r[1].tick_volume/avg:0.0;
   if(e.volx>=InpVolMult)
   {
      if(r[1].close>r[1].open) e.bull+=10;
      else if(r[1].close<r[1].open) e.bear+=10;
   }

   // 6) Session (10 to both sides when active)
   e.sess=SessionName(e.sessActive);
   if(e.sessActive){ e.bull+=10; e.bear+=10; }

   if(!Get1(hATR,0,e.atr)) return false;
   return true;
}

int DecideSignal(const SEval &e)
{
   g_spread=SymbolInfoDouble(_Symbol,SYMBOL_ASK)-SymbolInfoDouble(_Symbol,SYMBOL_BID);
   if(g_spread>InpMaxSpread) return 0;
   if(e.bull>=InpMinScore && e.bull-e.bear>=InpMinGap) return 1;
   if(e.bear>=InpMinScore && e.bear-e.bull>=InpMinGap) return -1;
   return 0;
}

//+------------------------------------------------------------------+
//| Logging / alerts                                                 |
//+------------------------------------------------------------------+
void Log(string ev,string detail)
{
   if(!InpLog) return;
   int h=FileOpen(InpLogFile,FILE_READ|FILE_WRITE|FILE_CSV|FILE_ANSI|FILE_SHARE_READ|FILE_SHARE_WRITE,',');
   if(h==INVALID_HANDLE) return;
   if(FileSize(h)==0)
      FileWrite(h,"time_server","symbol","tf","event","dir","entry","sl","tp1","tp2","tp3","bull","bear","detail");
   FileSeek(h,0,SEEK_END);
   FileWrite(h,TimeToString(TimeCurrent(),TIME_DATE|TIME_SECONDS),_Symbol,PeriodStr((ENUM_TIMEFRAMES)_Period),
             ev,(g_dir>0)?"BUY":"SELL",
             DoubleToString(g_entry,_Digits),DoubleToString(g_sl,_Digits),
             DoubleToString(g_tp[0],_Digits),DoubleToString(g_tp[1],_Digits),DoubleToString(g_tp[2],_Digits),
             g_e.bull,g_e.bear,detail);
   FileClose(h);
}

void Notify(string ev,string detail)
{
   string side=(g_dir>0)?"BUY":"SELL";
   string msg=StringFormat("NEXA-SMC %s %s %s | %s %s",_Symbol,PeriodStr((ENUM_TIMEFRAMES)_Period),side,ev,detail);
   Print(msg);
   if(InpAlert) Alert(msg);
   if(InpPush)  SendNotification(msg);
   Log(ev,detail);
}

//+------------------------------------------------------------------+
//| Plan handling                                                    |
//+------------------------------------------------------------------+
void MakeLine(string name,double price,color col,ENUM_LINE_STYLE st,string tip)
{
   if(ObjectFind(0,name)<0) ObjectCreate(0,name,OBJ_HLINE,0,0,price);
   ObjectSetDouble(0,name,OBJPROP_PRICE,price);
   ObjectSetInteger(0,name,OBJPROP_COLOR,col);
   ObjectSetInteger(0,name,OBJPROP_STYLE,st);
   ObjectSetInteger(0,name,OBJPROP_WIDTH,1);
   ObjectSetInteger(0,name,OBJPROP_SELECTABLE,false);
   ObjectSetString(0,name,OBJPROP_TOOLTIP,tip);
}

void OpenPlan(int dir)
{
   double bid=SymbolInfoDouble(_Symbol,SYMBOL_BID);
   double ask=SymbolInfoDouble(_Symbol,SYMBOL_ASK);
   double risk=g_e.atr*InpSLATR;
   if(risk<=0) return;

   g_dir=dir;
   g_entry=(dir>0)?ask:bid;
   g_sl=g_entry-dir*risk;
   g_tp[0]=g_entry+dir*risk*InpRR1;
   g_tp[1]=g_entry+dir*risk*InpRR2;
   g_tp[2]=g_entry+dir*risk*InpRR3;
   for(int k=0;k<3;k++) g_hit[k]=false;
   g_planTime=TimeCurrent();

   MakeLine("NXS_LV_ENTRY",g_entry,clrSilver,STYLE_SOLID,"Entry");
   MakeLine("NXS_LV_SL",g_sl,clrTomato,STYLE_SOLID,"SL");
   MakeLine("NXS_LV_TP1",g_tp[0],clrLimeGreen,STYLE_DASH,"TP1");
   MakeLine("NXS_LV_TP2",g_tp[1],clrLimeGreen,STYLE_DASH,"TP2");
   MakeLine("NXS_LV_TP3",g_tp[2],clrLimeGreen,STYLE_DASH,"TP3");

   datetime t0=iTime(_Symbol,_Period,0);
   string an="NXS_ARW_"+IntegerToString((long)t0);
   ObjectCreate(0,an,(dir>0)?OBJ_ARROW_BUY:OBJ_ARROW_SELL,0,t0,g_entry);
   ObjectSetInteger(0,an,OBJPROP_COLOR,(dir>0)?clrLimeGreen:clrTomato);

   string det=StringFormat("score %d/%d | entry %s SL %s TP1 %s TP2 %s TP3 %s",
                           (dir>0)?g_e.bull:g_e.bear,(dir>0)?g_e.bear:g_e.bull,
                           DoubleToString(g_entry,_Digits),DoubleToString(g_sl,_Digits),
                           DoubleToString(g_tp[0],_Digits),DoubleToString(g_tp[1],_Digits),
                           DoubleToString(g_tp[2],_Digits));
   Notify("PLAN OPENED",det);
}

void ClosePlan(string reason)
{
   int top=0;
   for(int k=0;k<3;k++) if(g_hit[k]) top=k+1;
   g_nPlans++;
   if(reason=="TP3") g_nTP3++;
   else if(reason=="BE") g_nBE++;
   else g_nSL++;

   Notify("PLAN CLOSED",StringFormat("%s (highest TP hit: %d)",reason,top));
   ObjectsDeleteAll(0,"NXS_LV_");
   g_dir=0;
   g_cool=0;
}

void UpdatePlan()
{
   if(g_dir==0) return;
   double px=(g_dir>0)?SymbolInfoDouble(_Symbol,SYMBOL_BID):SymbolInfoDouble(_Symbol,SYMBOL_ASK);
   bool be=(InpBE && g_hit[0]);
   double stop=be?g_entry:g_sl;

   bool stopHit=(g_dir>0)?(px<=stop):(px>=stop);
   if(stopHit){ ClosePlan(be?"BE":"SL"); return; }

   for(int k=0;k<3;k++)
   {
      if(g_hit[k]) continue;
      bool h=(g_dir>0)?(px>=g_tp[k]):(px<=g_tp[k]);
      if(h)
      {
         g_hit[k]=true;
         ObjectSetInteger(0,"NXS_LV_TP"+IntegerToString(k+1),OBJPROP_STYLE,STYLE_DOT);
         ObjectSetInteger(0,"NXS_LV_TP"+IntegerToString(k+1),OBJPROP_COLOR,clrGray);
         Notify("TP"+IntegerToString(k+1)+" HIT","");
      }
   }
   if(g_hit[2]) ClosePlan("TP3");
}

//+------------------------------------------------------------------+
//| New bar logic                                                    |
//+------------------------------------------------------------------+
void OnNewBar()
{
   if(!Evaluate(g_e)){ g_lastBar=0; return; }   // data not ready, retry next tick
   g_ready=true;
   g_cool++;
   g_sig=DecideSignal(g_e);
   if(g_first){ g_first=false; return; }        // never open a plan on the attach bar
   if(g_dir==0 && g_sig!=0 && g_cool>=InpCooldownBars) OpenPlan(g_sig);
}

//+------------------------------------------------------------------+
//| Panel                                                            |
//+------------------------------------------------------------------+
void SetLine(int idx,string txt,color col,int size=9)
{
   string n="NXS_L"+IntegerToString(idx);
   if(ObjectFind(0,n)<0)
   {
      ObjectCreate(0,n,OBJ_LABEL,0,0,0);
      ObjectSetInteger(0,n,OBJPROP_CORNER,CORNER_LEFT_UPPER);
      ObjectSetInteger(0,n,OBJPROP_ANCHOR,ANCHOR_LEFT_UPPER);
      ObjectSetInteger(0,n,OBJPROP_SELECTABLE,false);
      ObjectSetString(0,n,OBJPROP_FONT,"Consolas");
   }
   int y=InpPanelY+8+idx*17+((idx>1)?6:0);
   ObjectSetInteger(0,n,OBJPROP_XDISTANCE,InpPanelX+10);
   ObjectSetInteger(0,n,OBJPROP_YDISTANCE,y);
   ObjectSetInteger(0,n,OBJPROP_FONTSIZE,size);
   ObjectSetInteger(0,n,OBJPROP_COLOR,col);
   ObjectSetString(0,n,OBJPROP_TEXT,txt);
}

void CreateBackground()
{
   string n="NXS_BG";
   ObjectCreate(0,n,OBJ_RECTANGLE_LABEL,0,0,0);
   ObjectSetInteger(0,n,OBJPROP_CORNER,CORNER_LEFT_UPPER);
   ObjectSetInteger(0,n,OBJPROP_XDISTANCE,InpPanelX);
   ObjectSetInteger(0,n,OBJPROP_YDISTANCE,InpPanelY);
   ObjectSetInteger(0,n,OBJPROP_XSIZE,380);
   ObjectSetInteger(0,n,OBJPROP_YSIZE,310);
   ObjectSetInteger(0,n,OBJPROP_BGCOLOR,C'18,22,30');
   ObjectSetInteger(0,n,OBJPROP_BORDER_TYPE,BORDER_FLAT);
   ObjectSetInteger(0,n,OBJPROP_COLOR,C'60,70,90');
   ObjectSetInteger(0,n,OBJPROP_SELECTABLE,false);
}

void DrawPanel()
{
   color cTxt=clrGainsboro, cBull=clrLimeGreen, cBear=clrTomato, cMute=clrSilver;
   string head=StringFormat("NEXA SMC PANEL v1   %s %s",_Symbol,PeriodStr((ENUM_TIMEFRAMES)_Period));
   SetLine(0,head,clrGold);

   if(!g_ready)
   {
      SetLine(1,"Loading data...",cMute,10);
      for(int i=2;i<=15;i++) SetLine(i,"",cMute);
      ChartRedraw();
      return;
   }

   // signal
   string sigTxt="WAIT";
   color  sigCol=cMute;
   int    sc=MathMax(g_e.bull,g_e.bear);
   if(g_sig>0){ sigTxt="BUY";  sigCol=cBull; sc=g_e.bull; }
   if(g_sig<0){ sigTxt="SELL"; sigCol=cBear; sc=g_e.bear; }
   SetLine(1,StringFormat("%s  %d/100",sigTxt,sc),sigCol,14);

   SetLine(2,StringFormat("BUY  %s %3d",BarStr(g_e.bull),g_e.bull),cBull);
   SetLine(3,StringFormat("SELL %s %3d",BarStr(g_e.bear),g_e.bear),cBear);

   SetLine(4,StringFormat("Bias %s:%s  %s:%s  %s:%s",
           PeriodStr(g_tf[0]),DirStr(g_e.tr[0]),PeriodStr(g_tf[1]),DirStr(g_e.tr[1]),
           PeriodStr(g_tf[2]),DirStr(g_e.tr[2])),cTxt);
   SetLine(5,StringFormat("ADX %.1f (%s)  RSI %.1f  ATR %.2f",g_e.adx,(g_e.pdi>g_e.mdi)?"+DI":"-DI",g_e.rsi,g_e.atr),cTxt);

   double spr=SymbolInfoDouble(_Symbol,SYMBOL_ASK)-SymbolInfoDouble(_Symbol,SYMBOL_BID);
   SetLine(6,StringFormat("Vol x%.1f   Spread %.2f %s",g_e.volx,spr,(spr<=InpMaxSpread)?"OK":"HIGH"),
           (spr<=InpMaxSpread)?cTxt:cBear);
   SetLine(7,"Session: "+g_e.sess,g_e.sessActive?cTxt:cMute);

   string st=(g_e.bos>0)?"BOS BULL":((g_e.bos<0)?"BOS BEAR":"RANGE");
   string zn=(g_e.pd>0)?"DISCOUNT":((g_e.pd<0)?"PREMIUM":"-");
   SetLine(8,"Structure: "+st+"  Zone: "+zn,cTxt);

   SetLine(9,"------------ LOCKED PLAN ------------",cMute);

   if(g_dir!=0)
   {
      color pc=(g_dir>0)?cBull:cBear;
      SetLine(10,StringFormat("%s ACTIVE since %s",(g_dir>0)?"BUY":"SELL",TimeToString(g_planTime,TIME_DATE|TIME_MINUTES)),pc);
      SetLine(11,StringFormat("Entry %s   SL %s",DoubleToString(g_entry,_Digits),DoubleToString(g_sl,_Digits)),cTxt);
      SetLine(12,StringFormat("TP1 %s %s  TP2 %s %s",DoubleToString(g_tp[0],_Digits),g_hit[0]?"[HIT]":"[ ]",
                              DoubleToString(g_tp[1],_Digits),g_hit[1]?"[HIT]":"[ ]"),cTxt);
      SetLine(13,StringFormat("TP3 %s %s   %s",DoubleToString(g_tp[2],_Digits),g_hit[2]?"[HIT]":"[ ]",
                              (InpBE&&g_hit[0])?"SL at entry":""),cTxt);
   }
   else
   {
      SetLine(10,"No active plan",cMute);
      int left=MathMax(0,InpCooldownBars-g_cool);
      SetLine(11,(g_cool<InpCooldownBars)?StringFormat("Cooldown: %d bar(s) left",left):"Waiting for next valid setup",cMute);
      SetLine(12,"",cMute);
      SetLine(13,"",cMute);
   }
   SetLine(14,StringFormat("Plans %d | TP3 %d | BE %d | SL %d",g_nPlans,g_nTP3,g_nBE,g_nSL),cTxt);
   SetLine(15,"Forward-test only. No orders placed.",cMute,8);
   ChartRedraw();
}

//+------------------------------------------------------------------+
int OnInit()
{
   g_tf[0]=InpTFHigh;
   g_tf[1]=(ENUM_TIMEFRAMES)_Period;
   g_tf[2]=InpTFLow;
   for(int k=0;k<3;k++)
   {
      hF[k]=iMA(_Symbol,g_tf[k],InpEmaFast,0,MODE_EMA,PRICE_CLOSE);
      hM[k]=iMA(_Symbol,g_tf[k],InpEmaMid ,0,MODE_EMA,PRICE_CLOSE);
      hS[k]=iMA(_Symbol,g_tf[k],InpEmaSlow,0,MODE_EMA,PRICE_CLOSE);
      if(hF[k]==INVALID_HANDLE||hM[k]==INVALID_HANDLE||hS[k]==INVALID_HANDLE) return INIT_FAILED;
   }
   hADX=iADX(_Symbol,_Period,InpADXPeriod);
   hRSI=iRSI(_Symbol,_Period,InpRSIPeriod,PRICE_CLOSE);
   hATR=iATR(_Symbol,_Period,InpATRPeriod);
   if(hADX==INVALID_HANDLE||hRSI==INVALID_HANDLE||hATR==INVALID_HANDLE) return INIT_FAILED;

   for(int k=0;k<3;k++){ g_tp[k]=0; g_hit[k]=false; }
   g_ready=false; g_first=true; g_dir=0; g_cool=999; g_lastBar=0;

   IndicatorSetString(INDICATOR_SHORTNAME,"NEXA SMC Panel");
   CreateBackground();
   DrawPanel();
   EventSetTimer(1);
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   for(int k=0;k<3;k++)
   {
      if(hF[k]!=INVALID_HANDLE) IndicatorRelease(hF[k]);
      if(hM[k]!=INVALID_HANDLE) IndicatorRelease(hM[k]);
      if(hS[k]!=INVALID_HANDLE) IndicatorRelease(hS[k]);
   }
   if(hADX!=INVALID_HANDLE) IndicatorRelease(hADX);
   if(hRSI!=INVALID_HANDLE) IndicatorRelease(hRSI);
   if(hATR!=INVALID_HANDLE) IndicatorRelease(hATR);
   ObjectsDeleteAll(0,"NXS_");
   ChartRedraw();
}

void OnTimer()
{
   DrawPanel();
}

int OnCalculate(const int rates_total,
                const int prev_calculated,
                const datetime &time[],
                const double &open[],
                const double &high[],
                const double &low[],
                const double &close[],
                const long &tick_volume[],
                const long &volume[],
                const int &spread[])
{
   datetime t0=iTime(_Symbol,_Period,0);
   if(t0!=0 && t0!=g_lastBar)
   {
      g_lastBar=t0;
      OnNewBar();
   }
   UpdatePlan();
   return(rates_total);
}
//+------------------------------------------------------------------+
