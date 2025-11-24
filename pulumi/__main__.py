from __future__ import annotations

import pulumi
from pulumi_azure_native import resources

from infra.config_loader import resolve_parameters
from infra.template_loader import load_template

deployment_template = load_template()
parameter_resolution = resolve_parameters()

deployment = resources.SubscriptionDeployment(
    "mission-landing-zone",
    deployment_name=parameter_resolution.deployment_name,
    location=parameter_resolution.location,
    properties=resources.DeploymentProperties(
        mode=resources.DeploymentMode.INCREMENTAL,
        template=deployment_template,
        parameters=parameter_resolution.parameters,
    ),
)

pulumi.export("deploymentName", deployment.name)
pulumi.export("deploymentOutputs", deployment.outputs)
