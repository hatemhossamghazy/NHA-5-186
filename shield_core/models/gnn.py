"""Function-level vulnerability detector over typed Joern edges."""

import torch
from torch import nn
from torch_geometric.nn import RGCNConv, global_max_pool, global_mean_pool


class GraphDetector(nn.Module):
    def __init__(self, features, relations, num_cwes, hidden=64, *, num_layers=2, dropout=0.2):
        super().__init__()
        self.project = nn.Linear(features, hidden)
        self.layers = nn.ModuleList(RGCNConv(hidden, hidden, relations) for _ in range(num_layers))
        self.cwe_head = nn.Linear(2 * hidden, num_cwes + 1)
        self.head = nn.Sequential(nn.Dropout(dropout), nn.Linear(2 * hidden, 1))

    def forward(self, graph):
        nodes = self.project(graph.x).relu()
        for layer in self.layers:
            nodes = nodes + layer(nodes, graph.edge_index, graph.edge_type).relu()
        pooled = [pool(nodes, graph.batch) for pool in (global_mean_pool, global_max_pool)]
        embedding = torch.cat(pooled, dim=1)
        return self.head(embedding).flatten(), self.cwe_head(embedding)


class SemanticGraphDetector(nn.Module):
    """Combine frozen node text with directed, relation-aware graph attention."""

    def __init__(
        self,
        features,
        relations,
        num_cwes,
        hidden=128,
        *,
        num_layers=3,
        heads=4,
        dropout=0.15,
        attention_dropout=0.1,
        readout_dropout=0.2,
    ):
        super().__init__()
        from torch_geometric.nn import TransformerConv

        self.relations = relations
        self.project = nn.Linear(features, hidden)
        self.edge_embedding = nn.Embedding(2 * relations, 32)
        self.layers = nn.ModuleList(
            TransformerConv(
                hidden,
                hidden // heads,
                heads=heads,
                edge_dim=32,
                dropout=attention_dropout,
                root_weight=False,
            )
            for _ in range(num_layers)
        )
        self.norms = nn.ModuleList(nn.LayerNorm(hidden) for _ in self.layers)
        self.dropout = nn.Dropout(dropout)
        self.mix = nn.Linear(hidden * (num_layers + 1), hidden)
        self.gate = nn.Linear(hidden, 1)
        self.readout = nn.Sequential(
            nn.Linear(2 * hidden, hidden),
            nn.LayerNorm(hidden),
            nn.GELU(),
            nn.Dropout(readout_dropout),
        )
        self.binary = nn.Linear(hidden, 1)
        self.cwe = nn.Linear(hidden, num_cwes + 1)

    def node_levels(self, graph):
        edges = torch.cat((graph.edge_index, graph.edge_index.flip(0)), dim=1)
        types = torch.cat((graph.edge_type, graph.edge_type + self.relations))
        attributes = self.edge_embedding(types)
        nodes = self.project(graph.x)
        levels = [nodes]
        for layer, norm in zip(self.layers, self.norms, strict=True):
            update = layer(norm(nodes), edges, attributes)
            nodes = nodes + self.dropout(torch.nn.functional.gelu(update))
            levels.append(nodes)
        return levels

    def pool_levels(self, levels, batch):
        from torch_geometric.nn import global_add_pool
        from torch_geometric.utils import softmax

        nodes = self.mix(torch.cat(levels, dim=-1))
        weights = softmax(self.gate(nodes), batch)
        pooled = torch.cat(
            (global_add_pool(weights * nodes, batch), global_max_pool(nodes, batch)),
            dim=-1,
        )
        return self.readout(pooled)

    def encode(self, graph):
        return self.pool_levels(self.node_levels(graph), graph.batch)

    def forward(self, graph):
        representation = self.encode(graph)
        return self.binary(representation).flatten(), self.cwe(representation)
