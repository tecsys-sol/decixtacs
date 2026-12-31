"use client";

import { Gauge, Route, Stethoscope, UserCheck } from "lucide-react";

import { PageHeader } from "@/components/common/page-header";
import { OnboardingTool, P2PTool, PlanTool, PrefixTool } from "@/components/ixp/tools";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useUrlState } from "@/hooks/use-url-state";

export default function IxpToolsPage() {
  const [f, setF] = useUrlState({ tab: "prefixes", asn: "" });
  const setAsn = (asn: string) => setF({ asn });
  return (
    <div className="space-y-6">
      <PageHeader
        title="IXP tools"
        description="Troubleshooting for staff: filtered prefixes, P2P graph accuracy, and new-member connection checks."
      />
      <Tabs value={f.tab} onValueChange={(v) => setF({ tab: v })}>
        <TabsList>
          <TabsTrigger value="prefixes">
            <Route /> Prefix filtering
          </TabsTrigger>
          <TabsTrigger value="p2p">
            <Stethoscope /> Customer P2P
          </TabsTrigger>
          <TabsTrigger value="plan">
            <Gauge /> P2P accuracy plan
          </TabsTrigger>
          <TabsTrigger value="onboarding">
            <UserCheck /> Onboarding check
          </TabsTrigger>
        </TabsList>
        <TabsContent value="prefixes">
          <PrefixTool asn={f.asn} setAsn={setAsn} />
        </TabsContent>
        <TabsContent value="p2p">
          <P2PTool asn={f.asn} setAsn={setAsn} />
        </TabsContent>
        <TabsContent value="plan">
          <PlanTool />
        </TabsContent>
        <TabsContent value="onboarding">
          <OnboardingTool asn={f.asn} setAsn={setAsn} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
